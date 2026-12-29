# Aividio API

Public reference for a self-hosted Aividio deployment, derived from the server's
OpenAPI 3.1 schema (API version 0.7.0). Requests and responses are JSON except `/metrics`
(Prometheus text format) and media downloads. Examples use two shell variables:

```bash
BASE=https://studio.aividio.com     # the hosted product; a self-hosted deployment uses its own origin
KEY=your-api-key             # an API key issued to you
```

## Authentication

All endpoints except `GET /health`, `GET /llms.txt` and `GET /v1/media/{token}` require an API key sent
as a Bearer token:

```http
Authorization: Bearer <api-key>
```

A missing, malformed, unknown or revoked key is answered with `401 Unauthorized` and an
`ErrorResponse` body (`error.code` `"unauthorized"`, legacy `detail` `"<reason>"`; see
[Errors](#errors)); do not retry with the same key. The OpenAPI schema models
the header as optional where it is accepted, but it is required in practice. `GET /health`
is a public probe; `GET /v1/media/{token}` takes no key at all — its signed token is
the credential.

## Rate limits

Requests draw from two per-key buckets: **read** (every `GET`) and **write** (every
`POST`). Reads never consume write budget and vice versa, so polling job status cannot
starve job creation. When a bucket is exhausted the server answers `429 Too Many
Requests` with a `Retry-After: <seconds>` header: wait the indicated time, then replay
the identical request. Rate-limit 429s are safe to retry after the pause; pair retries
of `POST /v1/jobs` with an `Idempotency-Key` so a replay cannot double-create. Bucket
sizes scale with your plan.

## Quotas

- Each plan carries a monthly render budget in seconds of finished video
  (`limits.monthly_render_seconds` in `GET /v1/account`). Every succeeded job adds its
  video length to `usage.render_seconds_used`.
- An exhausted budget makes the creation endpoints answer `429` with `error.code`
  `"quota_exceeded"` (legacy `detail`: `"monthly render quota exceeded"`) and
  `Retry-After` set to the seconds until the next billing period. A batch or experiment
  whose estimated length does not
  fit the remaining budget is rejected as a whole (`"these jobs would exceed the monthly
  render quota"`), so a rejected batch never queues a partial set of jobs.
- The budget resets at the start of each billing period. Review usage with
  `GET /v1/account` or `GET /v1/analytics`; the plan sets the budget, the concurrency
  limit and the rate limits.

## Concurrency limit

Each plan allows a fixed number of unfinished jobs at once
(`limits.max_concurrent_jobs` in `GET /v1/account`: free 1, pro 3, business 10).
Unfinished means `queued` or `running`; `usage.jobs_running` counts both.

**Single-job endpoints do not queue past the limit.** When the tenant already has
that many unfinished jobs, `POST /v1/jobs`, `POST /v1/jobs/{job_id}/edits` and
`POST /v1/jobs/{job_id}/exports` create nothing and answer:

```http
HTTP/1.1 429 Too Many Requests
Retry-After: 30
X-Request-ID: a1b2c3d4e5f67890a1b2c3d4e5f67890

{
  "detail": "concurrency limit reached",
  "error": {
    "code": "concurrency_limit_reached",
    "message": "concurrency limit reached",
    "status": 429,
    "retryable": true,
    "request_id": "a1b2c3d4e5f67890a1b2c3d4e5f67890",
    "details": {"retry_after_s": 30}
  }
}
```

`Retry-After` is always `30` for this case. It is a polling hint, not a promise: the
slot frees only when one of your jobs reaches `succeeded`, `failed` or `cancelled`
(`POST /v1/jobs/{job_id}/cancel` frees it at once). Wait, then replay the identical
request with the same `Idempotency-Key`. The concurrency check runs before the monthly
budget check, so a tenant at both limits sees this reason first.

**Batches queue instead.** `POST /v1/batches` accepts more jobs than the limit: the
extra jobs stay `queued`, and workers start at most `max_concurrent_jobs` of them at
once. A batch is refused only when the total of unfinished jobs plus its topics would
exceed ten times the limit (free 10, pro 30, business 100), or would not fit the
monthly budget. That refusal is `429` with a `detail` such as
`"too many queued jobs: 31 would exceed this plan's limit of 30"` and **no
`Retry-After` header**: retrying the same batch fails again until enough jobs finish,
so send fewer topics or wait. `POST /v1/experiments` follows the batch rules. To make
many videos, use a batch instead of a loop of `POST /v1/jobs`.

## Idempotency

`POST /v1/jobs` accepts an optional `Idempotency-Key` header (string, at most 128
characters), scoped to your API key. Choose a fresh key for each logical job (a UUID
works) and reuse it only for retries of that same request: a replay of a known key
returns the job originally created for it instead of queueing a duplicate. A replay
with a different `topic`, explicit `template`, `source_upload_id`, `captions` options,
`script`, `voice`, `speed` or `visuals` answers `409`. Only `POST /v1/jobs` honors the header.

## Errors

Every native non-2xx (`4xx` and `5xx`) response returns the uniform `ErrorResponse` JSON
envelope containing both the legacy top-level `detail` field (preserved for backward
compatibility) and a canonical structured `error` object, plus an `X-Request-ID`
response header. See [docs/ERRORS.md](ERRORS.md) for the complete stable error-code
catalog.

```json
{
  "detail": "rate limit exceeded",
  "error": {
    "code": "rate_limited",
    "message": "rate limit exceeded",
    "status": 429,
    "retryable": true,
    "request_id": "a1b2c3d4e5f67890a1b2c3d4e5f67890",
    "details": {
      "retry_after_s": 5
    }
  }
}
```

- **Envelope fields**:
  - `detail` (`string | array | object`, always present): legacy FastAPI detail payload
    kept verbatim for backward compatibility.
  - `error.code` (`string`, `snake_case`, always present): stable machine-readable code
    from [docs/ERRORS.md](ERRORS.md) — use this to distinguish `429` cases
    (`rate_limited`, `concurrency_limit_reached`, `quota_exceeded`), `409` conflicts
    (`conflict`, `idempotency_conflict`), and `503` failures (`service_unavailable`,
    `database_unavailable`, `server_busy`, `storage_unavailable`).
  - `error.message` (`string`, always present): human-readable summary; never leaks
    stack traces or submitted secrets.
  - `error.status` (`integer`, always present): HTTP status code (`400`–`599`), matching
    the HTTP response status.
  - `error.retryable` (`boolean`, always present): `true` when retrying the same request
    later (honoring `Retry-After` if present) may succeed.
  - `error.request_id` (`string`, always present): correlation identifier matching the
    `X-Request-ID` response header.
  - `error.details` (`object`, omitted when absent): optional structured context such as
    `{"errors": [...]}` for `422` validation failures, `{"retry_after_s": <int>}` when
    `Retry-After` is set, or conflict metadata (for example, `existing_id`).
- **Request correlation (`X-Request-ID`)**: Clients may send `X-Request-ID` matching
  `^[A-Za-z0-9._-]{8,64}$`; valid values are echoed in both the `X-Request-ID` response
  header and `error.request_id`. When omitted or invalid, the server generates a
  32-character lowercase hexadecimal UUID. `X-Request-ID` is always present, including on
  `429` rate-limit responses, `503` overload responses, and unhandled `500` internal
  errors.
- **Validation failures (`422`)**: `detail` is the list of field errors and
  `error.details.errors` mirrors it (`error.code` `"validation_error"`,
  `error.retryable` `false`). Each item carries `loc` (array locating the offending
  input), `msg`, and `type` (strings). Submitted values (`input`), Pydantic `ctx`, `url`,
  and unvalidated extra field names are stripped so secrets that fail validation never
  appear in the response:

```json
{
  "detail": [{"loc": ["body", "topic"], "msg": "String should have at least 3 characters",
               "type": "string_too_short"}],
  "error": {
    "code": "validation_error",
    "message": "Request validation failed",
    "status": 422,
    "retryable": false,
    "request_id": "trace-ABC.123",
    "details": {
      "errors": [{"loc": ["body", "topic"], "msg": "String should have at least 3 characters",
                  "type": "string_too_short"}]
    }
  }
}
```

- **Compatibility exceptions**: The Descript adapter (`/v1/descript/*`) preserves its
  `DescriptError` (`{"error": "<code_str>", "message": "..."}`) wire format for
  `400/401/403/404/409/429` responses (unhandled runtime `500` errors still return
  `ErrorResponse` with `X-Request-ID`), and `GET /ready` returns its dependency status
  object (`{"status": "degraded", ...}`) on `503`.

Any authenticated endpoint may also return `401` or `429`; the sections below list the
remaining status codes documented for each endpoint.

## The `JobOut` object

Every job endpoint returns `JobOut`, and `BatchOut.jobs` nests it.

| Field | Type | Description |
|---|---|---|
| `id` | string (uuid) | Job identifier used in job paths |
| `topic` | string | Requested topic |
| `template` | string | Template used for rendering |
| `source_job_id` | string (uuid) or null | Set when this job came from the edits endpoint, otherwise null |
| `status` | string | `queued`, `running`, `succeeded`, `failed` or `cancelled` |
| `stage` | string or null | Current pipeline stage while the job runs: `research`, `script`, `media`, `narration`, `timeline`, `render`; director jobs (docs/pipeline/PIPELINE.md): `brief`, `research`, `angle`, `outline`, `script`, `critic`, `verify`, `shots`, `assets`, `vision`, `voice`, `timing`, `assembly`, `final_qa`, `publish` |
| `progress` | number | Worker-reported progress value |
| `detail` | string or null | Human-readable detail for the current stage |
| `attempts` | integer | Number of processing attempts so far |
| `error` | string or null | Error message once the job has failed |
| `result` | object or null | Result payload once the job has succeeded. Director jobs add `director`: `stages` (id, label, status, attempts, score, threshold, degraded, problems, cost_usd, tokens, seconds), `cost_usd`, `cap_usd`, `degraded`, `failed`; a failed director job keeps `{"director": ...}` here. `warnings` (list of strings) is present when the video was made with less than was asked, e.g. no effects pack |
| `created_at` | string (date-time) | When the job was queued |
| `started_at` | string (date-time) or null | When processing began |
| `finished_at` | string (date-time) or null | When the job reached a terminal status |
| `source_upload_id` | string (uuid) or null | The upload a captioning job was made from |
| `options` | object or null | That job's `CaptionOptions` for a captioning job; for a topic job, only the options the caller set: `script`, `voice`, `speed`, `visuals`, and `transition`/`effects` when not the default (null when none), plus the values a channel profile filled in and `channel` (see `channel_id`) |
| `quarantined` | boolean | `true` while the job is quarantined in the dead-letter state after exhausting worker-lost attempts |
| `quarantine` | object or null | Dead-letter metadata (`quarantined`, `reason`, `error`, `attempts`, `quarantined_at`, `requeued_count`, and optional `last_requeued_at` / `requeue_reason`), or `null` if never quarantined |

## Endpoints

### `POST /v1/descript/jobs/import/drive_media`

Queue 1–100 audio, video or still files into the authenticated workspace media library. Send a bearer key and
`X-Studio-Media-Rights` with `customer-owned`, `cleared-commercial-license` or `public-domain`. This declares
that the authenticated key holder has the stated rights to every file in the request. Studio stores the key
identifier, declaration and time with each verified asset. An optional `Idempotency-Key` replays the same batch.

Provide `add_media` as a map from file names or relative folder paths to either `{"url":"https://…"}` or
`{"content_type":"audio/wav","file_size":40044}`. The latter receives a private three-hour PUT URL. Send the entire
file with `Content-Type: application/octet-stream`. Identical replays of an accepted PUT are safe. Mixed batches wait
for all direct files, or for their deadline, before fetching URL sources. A successfully verified file stays in the
library if a later file fails, expires or the user cancels the batch. The job reports individual outcomes and the
exact sum of imported audio and video durations. Still images have no duration. A public HTTPS `callback_url` receives the signed terminal
job status. Workspace media transcription is unavailable.

Omit `folder_id`, pass `root`, or supply an owned folder UUID returned by an earlier import. Forward-slash paths
create nested folders. All API and worker processes must share the media library catalog and configured data root.

### `GET /v1/studio/drive-media/imports/{job_id}/assets`

Find each submitted path, its folder, import state and any successfully imported library asset ID.

### `GET /v1/studio/drive-media/assets/{asset_id}`

Read an owned library asset's verified filename, content type, size, SHA-256 and optional duration in milliseconds.

### `GET /v1/studio/drive-media/assets/{asset_id}/content`

Download the owned original bytes after checking the stored digest. This endpoint requires a bearer key.

### `GET /health`

Unauthenticated liveness probe. Parameters: none.
Responses: `200` — a JSON object.

```bash
curl -s "$BASE/health"
```

### `GET /ready`

Readiness probe (no auth): `200 {"status":"ok","database":"ok","redis":"ok","storage":"ok","config":"ok"}` when both
dependencies answer, `VS_DATA_DIR` takes a new file and the production config is valid. `503
{"status":"degraded", ...}` names which one is down; `"config":"bad"` comes with `"config_problems"` listing the
settings to fix (`VS_ENV=production` only, see `docs/OPERATIONS.md`). `/health` is
liveness only.

When the data directory is not writable, routes that create jobs (`POST /v1/jobs`, `/v1/batches`, `/v1/experiments`,
`/v1/jobs/{id}/edits`, `/v1/jobs/{id}/exports`) return `503 {"detail":"storage unavailable"}` with `Retry-After: 30` and
create no job.

A `VS_DATABASE_URL` that cannot be parsed, or names an unknown database driver, stops the server at start with a clear
error. The error does not quote the URL.

When the database is unavailable, every endpoint that needs it returns `503 {"detail":"database unavailable"}`
with `Retry-After: 5`.

When the server already has `VS_API_MAX_INFLIGHT` requests in flight (default 50), or no database connection frees up
within `VS_DB_POOL_TIMEOUT_S`, an endpoint returns `503 {"detail":"server busy, retry shortly"}` with `Retry-After: 1`.
`/health` and `/v1/media/{token}` are not limited.

### `GET /metrics`

Prometheus text-format exposition. Job counts come from the database, so they include
every worker process, across all tenants. This route takes the server's `VS_METRICS_TOKEN`, not a
tenant API key.

Parameters: `Authorization: Bearer <VS_METRICS_TOKEN>` header.
Responses: `200` — `text/plain` metrics exposition; `401` — missing or wrong token; `503` — `VS_METRICS_TOKEN`
is not set on the server, so the route is off.

```bash
curl -s -H "Authorization: Bearer $VS_METRICS_TOKEN" "$BASE/metrics"
```

### `POST /v1/jobs`

Queue one video for generation. An accepted job starts with `status` `queued`.

Parameters: `Authorization` header (see Authentication); optional `Idempotency-Key`
header (string, at most 128 characters — see Idempotency).

Request body (`application/json`, required) — `JobCreate`:

| Field | Type | Required | Constraints / default |
|---|---|---|---|
| `topic` | string | yes, unless `source_upload_id` or `source` is set | 3–500 characters (optional title override when `source` is set) |
| `template` | string | no | Defaults to `"bold"`; a template name from `GET /v1/templates`, or `"auto"` for the tenant's current `GET /v1/recommendations` pick (resolved once, at creation) |
| `source_upload_id` | string (uuid) | no | A `ready` upload from `POST /v1/uploads`: caption that video instead of generating one. The job's `topic` becomes the file name and `template` the caption style |
| `captions` | object | no | Only with `source_upload_id` — `CaptionOptions`, below |
| `script` | string | no | Narrate this text instead of a written script; not with `source_upload_id`. 20–5000 characters, at most 40 narration lines after splitting on `. ! ? …` (and CJK/Arabic marks; `2.5` and `1,000` are not breaks) and at each `<break>`. May use [script markup](#script-markup): blank lines for scenes, `[notes]` for visuals, `<break 1s>` for pauses; malformed markup is `422`. The `topic` becomes the title and the footage search term (a scene's `[note]` replaces the search term for that scene). Research and the director pipeline are skipped; a script that reads as medical fails the job (`error` says why) unless the operator set `VS_RESEARCH=off`. Echoed in `JobOut.options.script`; an `Idempotency-Key` replay with a different script is `409` |
| `transition` | string | no | Scene transition, default `"auto"` (the template's own). `"none"` = hard cuts. `"film-burn"`, `"film-gate"`, `"glitch"` = FilmFusion pack transitions (need `effects: true`; without the pack the template's plain transition is used and `result.warnings` says so). Any other name from `GET /v1/transitions` is a plain ffmpeg xfade (`fade`, `dissolve`, `slideup`, `circleopen`, …) that needs no pack. Unknown name: `422`. Topic jobs only |
| `effects` | boolean | no | Default `true`: the template's effects preset from the FilmFusion pack (colour grade, film/VHS texture, caption font, SFX, music bed). `false` = none of these; transitions still follow `transition`. When the server has no pack, the video still renders, with plain xfade transitions, and `result.warnings` says so. Topic jobs only |
| `music` | string | no | Optional music bed track id from the effects pack (e.g. `"music-dark-meditations"`), or `"none"` to disable the template's music bed. Topic jobs only |
| `webhook_url` | string | no | `https` URL, at most 2048 characters, no username or password, host resolving to public addresses only (`422` otherwise). Needs a signing secret first (`422` without one). Gets one signed `POST` when the job finishes; see [Webhooks](#webhooks). An `Idempotency-Key` replay with a different URL is `409` |
| `webhook_events` | string[] | no | Opt-in event list for `webhook_url`: `"job.terminal"` and/or `"job.stage"` (requires `webhook_url`, `422` otherwise). When omitted, inherits the authenticating API key's `key_stage_events` and the tenant's `stage_events` setting from `PUT /v1/webhooks/config` (both default off). An `Idempotency-Key` replay with different `webhook_events` is `409` |
| `voice` | string | no | A voice `id` from `GET /v1/voices`; not with `source_upload_id`. Default: the template's voice (`voice` in `GET /v1/templates`) when it is installed on this server, else the server's voice (`VS_KOKORO_VOICE`); an espeak server ignores template voices. A voice that is not installed is `422`; so is any voice on a server that narrates with espeak (`VS_TTS_PROVIDER=espeak`): espeak voices are not mapped to Kokoro ones, so a job never silently gets a voice the caller did not pick. A `voicebox:<profile id>` voice narrates with the tenant's own Voicebox server (see [Voicebox](#voicebox-bring-your-own-voices)); it needs a saved connection that lists that profile (`422` otherwise, `503` when the Voicebox cannot be reached). Echoed in `JobOut.options.voice` |
| `voiceover_upload_id` | string (uuid) | no | A `ready` audio upload (`kind: "audio"`, see [Voiceovers](#voiceovers)) that narrates the video instead of text-to-speech. Needs `topic` (the title and fallback footage search term); not with `source_upload_id`, `script`, `voice` or `speed` (`422`). Another tenant's or an unknown upload is `404`; one that is not `ready` is `409`; a video upload, a voiceover longer than the plan's video length minus the template's closing hold (`tail_ms`, 400–1200 ms), or a server without speech recognition (the `asr` extra) is `422`. Echoed in `JobOut.options.voiceover_upload_id`; an `Idempotency-Key` replay with a different one is `409` |
| `source` | object | no | Multimodal source input (VS-08-011): `{"kind": "url", "url": "https://..."}` (or `{"url": ...}`, validated through `providers/netguard.py` on admission and every redirect hop), `{"kind": "pdf", "upload_id": "<uuid>"}` (or `{"pdf_upload_id": "<uuid>"}`, a `ready` `.pdf` upload from `POST /v1/uploads`), `{"kind": "social_post", "text": "...", "author_handle": "...", "platform": "..."}` (or `{"text": "..."}`), or `{"kind": "audio", "upload_id": "<uuid>", "language": "en"}` (or `{"audio_upload_id": "<uuid>"}`, a `ready` audio upload transcribed into word-timed captions with matched visuals). Not with `source_upload_id`, `script`, or `voiceover_upload_id` (`422`); audio sources also disallow `voice`/`speed` (`422`). Another tenant's or unknown upload is `404`; unready upload is `409`. Echoed in `JobOut.options.source`; an `Idempotency-Key` replay with a different source is `409` |
| `caption_style` | string | no | A caption style `id` from `GET /v1/caption-styles`; not with `source_upload_id` (uploads use `captions.style`). Replaces the template's static captions with that style's animated caption track, timed per word (Whisper word timings when the `asr` extra is installed, else the cue's time shared by word length). Default (omitted): the template's own captions, exactly as before. Burned-in captions are on either way. Unknown id is `422`. A job with a caption style runs the one-shot pipeline even when `VS_PIPELINE=director` |
| `caption_font` | string (uuid) | no | A font `id` from `GET /v1/caption-fonts` (this tenant's). Another tenant's or a deleted font is `404`. Without `caption_style` it changes only the template captions' font |
| `caption_emoji` | boolean | no | Icons above key words (money, fast, idea …) on or off; needs `caption_style` (`422` without). Default: the style's own setting |
| `speed` | number | no | 0.7–1.3, narration speed; 1.0 is the voice's natural pace (about 172 wpm). Default: the template's pace. Works with every engine (espeak: 172 × speed wpm; Voicebox: the audio's tempo is changed by this factor); not with `source_upload_id`. The director pipeline keeps its own 140–160 wpm pace gate and ignores it. Echoed in `JobOut.options.speed` |
| `channel_id` | string (uuid) | no | A channel profile `id` from `POST /v1/channels` (this tenant's; another tenant's is `404`); not with `source_upload_id` (`422`). The profile's current `voice`, `speed`, `caption_style` and `template` fill in whatever this request leaves out (a voiceover job takes no voice or speed). The job records `options.channel` = `{id, slug, version, youtube_channel_id}`; later profile edits do not change it. An `Idempotency-Key` replay is compared with the profile version the first request used; a different `channel_id` is `409`. See [Channel profiles](#channel-profiles) |
| `preset_id` | string (uuid) | no | A preset `id` from `POST /v1/presets` (`kind` `preset`; another tenant's or a brand kit's is `404`); not with `source_upload_id` (`422`). Its saved `template`, `voice`, `speed`, `visuals`, `transition`, `effects`, `caption_style`, `caption_font` and `caption_emoji` fill in whatever this request leaves out. The job copies the values and records `options.preset` = `{id, name, kind}`; later edits or deletion do not change it. An `Idempotency-Key` replay with a different `preset_id` is `409`. See [Presets and brand kits](#presets-and-brand-kits) |
| `brand_kit_id` | string (uuid) | no | A brand kit `id` (`kind` `brand_kit`). Fills `caption_style`, `caption_font` and `caption_emoji` after the preset and before the channel; recorded as `options.brand_kit`. Same rules as `preset_id` |
| `visuals` | string | no | `"ai"` (paid AI images, plus an AI clip for the first scenes) or `"stock"` (free Pexels/Pixabay footage, else procedural; **no paid media call is made**). Default: `"ai"` on a server whose `VS_MEDIA_PROVIDER` is `replicate` or `fal`, else `"stock"` (see `GET /v1/visuals`). Any other value is `422`; not with `source_upload_id` (`422`). `"ai"` on a server without a Replicate or fal key falls back to stock and the job's `result.warnings` says so. With the director pipeline, `"stock"` gives it no image generators. Echoed in `JobOut.options.visuals` |
| `scene_media_ids` | string[] (uuid) | no | 1–40 tenant media library item IDs (`image`, `clip`, or `logo` from `POST /v1/media`) used in order as scene visuals; their rights attestation is written into each scene asset's timeline `provenance`. Unknown or another tenant's ID is `404`; a `music` item is `422`; not with `source_upload_id` (`422`) |
| `music_media_id` | string (uuid) | no | A tenant media library `music` item ID from `POST /v1/media` used as the background music bed (sidechain-ducked under narration by default, with rights attestation in `provenance`). Unknown or another tenant's ID is `404`; non-`music` category is `422`; not with `source_upload_id` (`422`) |
| `music_gain_db` | number | no | `-48`–`0` dB background music level override (default `-18.0`); requires `music_media_id` (`422` without) |
| `music_duck` | boolean | no | Sidechain-duck the library music bed under narration (default `true`); requires `music_media_id` (`422` without) |
| `logo_media_id` | string (uuid) | no | A tenant media library `logo` or `image` item ID from `POST /v1/media` composited as a corner RGBA watermark overlay. Unknown or another tenant's ID is `404`; non-`logo`/`image` category is `422`; not with `source_upload_id` (`422`) |
| `logo_corner` | string | no | Watermark corner: `top-left`, `top-right` (default), `bottom-left`, or `bottom-right`; non-default values require `logo_media_id` (`422` without) |
| `visual_style` | string | no | Alias: `style`. Built-in visual style slug (`photorealistic`, `anime`, `watercolor`, `claymation`, `cinematic`, `comic`, `3d-render`, `oil-painting`, `minimalist`, `retro-pixel`) or a tenant-owned custom visual style UUID/slug from `POST /v1/visual-styles` (another tenant's custom style UUID is `404`; unknown slug is `422`). Mapped into fal.ai image and video prompts; recorded in `JobOut.options.visual_style` and timeline asset `provenance.visual_style`. Topic jobs only (`422` with `source_upload_id`) |
| `quality_tier` | string | no | Alias: `model_tier`. fal.ai model quality tier: `"standard"` (default), `"high"`, or `"ultra"` (see `GET /v1/visual-styles`). Maps to configurable fal.ai image/video models (`VS_FAL_*_MODEL`); per-job fal cost cap (`VS_FAL_MAX_USD_PER_JOB`) always applies. Operators may restrict tiers per plan via `VS_FAL_PLAN_TIERS_<PLAN>` (`403` when disallowed). Recorded in `JobOut.options.quality_tier` and timeline asset `provenance.quality_tier`. Topic jobs only (`422` with `source_upload_id`) |
| `research_mode` | string | no | `"auto"` or `"researched"`. `"researched"` forces fact-sheet gathering, claim-only scripting with study/author/year attribution, and strict verification (at most one rewrite before failing the job with a user-facing reason) on any non-medical science or psychology topic. Topic jobs only (`422` with `source_upload_id`, `script`, `source`, or `voiceover_upload_id`) |

Caption options are echoed in `JobOut.options` (`caption_style`, `caption_font`, `caption_emoji`) and recorded in
the job's `timeline.json` (`caption_preset`, and `caption_font` with the font copied into the job directory, so a
later font delete does not change a finished video). An `Idempotency-Key` replay with different caption options is
`409`.

The voice, engine and speed that narrated a job are recorded in its `narration.json` (`engine`, `voice`,
`speed`) and in the timeline's `narration` asset `provenance`.

A finished topic job records its visuals in `result.visuals`: `{"requested": "ai" | "stock" | "default", "used":
"ai" | "stock"}`, plus `warning` when `"ai"` fell back to stock (the same text is in `result.warnings`). Each
visual's source (`replicate`, `fal`, `pexels`, `pixabay`, `procedural`) is in the timeline's asset `provenance`.

`429` responses: `{"detail": "concurrency limit reached"}` with `Retry-After: 30` when the tenant already has
`max_concurrent_jobs` jobs `queued` or `running` — the job is **not** queued (see
[Concurrency limit](#concurrency-limit); use `POST /v1/batches` to queue more); `{"detail": "monthly render quota
exceeded"}` with `Retry-After` until the next period; or a rate-limit `429`.

#### Voiceovers

Bring your own narration: upload a recording with `POST /v1/uploads` (a `.wav`, `.mp3`, `.m4a` or `.flac` file name makes
it an audio upload), then create a job with `topic` and `voiceover_upload_id`. The job:

- decodes the recording (ffmpeg, local file only, demuxer forced to what the upload check found) into 22.05 kHz
  mono WAV, loudness-normalised to -16 LUFS, so a quiet recording still pushes the template's music bed down
  (the bed is side-chain ducked under the narration exactly as under text-to-speech);
- transcribes it with Whisper (`VS_UPLOAD_WHISPER_MODEL`, language detected) into word timings, cached in the
  job's `words.json`;
- splits the words into sentences at `. ! ?`, at pauses of 0.9 s or more, and at 30 words (at most 40 sentences;
  the shortest are merged). Each sentence is one scene: its visual starts where the sentence starts speaking,
  and its footage search term is its three longest words (or the topic);
- captions are the recognised words at their recognised times; the video lasts as long as the recording plus the
  template's closing hold.

Research, text-to-speech and the director pipeline do not run. A recording whose transcript reads as medical
fails the job (`error` says why) unless the operator set `VS_RESEARCH=off`, as for a custom `script`.
`narration.json` and the timeline's `narration` asset provenance record `engine: "voiceover"`, `source:
"upload"`, `license: "user-supplied"` and the `upload_id`. Purging the job also deletes the voiceover upload
unless another unfinished job uses it; it cannot be deleted, and does not expire, while a queued or running job
uses it.

```bash
VO_ID=$(curl -s -X POST "$BASE/v1/uploads" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d "{\"filename\": \"take2.mp3\", \"size_bytes\": $(stat -f%z take2.mp3)}" | jq -r .id)
curl -s -X PATCH "$BASE/v1/uploads/$VO_ID" -H "Authorization: Bearer $KEY" -H "Upload-Offset: 0" --data-binary @take2.mp3
curl -s -X POST "$BASE/v1/uploads/$VO_ID/complete" -H "Authorization: Bearer $KEY"
curl -s -X POST "$BASE/v1/jobs" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d "{\"topic\": \"How tides work\", \"template\": \"cinematic\", \"voiceover_upload_id\": \"$VO_ID\"}"
```

`CaptionOptions` (every field optional):

| Field | Type | Default | Meaning |
|---|---|---|---|
| `style` | string | `"pop"` | A caption style id from `GET /v1/caption-styles` |
| `remove_silences` | boolean | `true` | Cut pauses, dead air before the first word and after the last |
| `silence_threshold_ms` | integer | `400` | 200–3000: pauses at least this long are cut (120 ms of breathing room stays on each side) |
| `silence_pace` | string | none | `natural` (pauses ≥ 0.6 s), `fast` (≥ 0.2 s) or `extra_fast` (≥ 0.1 s); overrides `silence_threshold_ms` |
| `remove_fillers` | boolean | `true` | Cut "um"/"uh"-type fillers and abandoned takes (a phrase restarted within 12 words) |
| `filler_words` | string[] | `[]` | Extra single-word or multi-word filler phrases to remove alongside language defaults |
| `replace_default_fillers` | boolean | `false` | When `true`, remove only `filler_words` instead of the built-in per-language filler list |
| `filler_language` | string or null | null | Language tag (`en`, `es`, `fr`, `de`, `pt`, `it`, `ja`, or BCP-47) for built-in fillers; defaults to detected/requested language |
| `max_phrase_gap_ms` | integer | `300` | 0–2000: maximum pause in ms between adjacent words in a multi-word filler phrase |
| `zoom` | boolean | `true` | Alternate framing on every jump cut and punch in on emphasis words (numbers, superlatives, "!") |
| `hook_title` | boolean | `true` | Show a title card for the first 2 s |
| `hook_text` | string or null | null | The hook text (≤ 80 chars). Null: the configured script provider writes one from the transcript, else the first sentence |
| `language` | string or null | null | ISO 639-1 code of the speech; null lets Whisper detect it |

A captioning job's stages are `upload` (probe, extract audio, find pauses), `transcribe` (Whisper word timings),
`cut` (edit decision list), `captions` (caption track, hook, zooms) and `render`. Its `result` adds `kind:
"upload"`, `style`, `language`, `source_duration_ms`, `removed_ms`, `cuts`, `zooms` and `hook`. It cannot be
edited or exported (`409`). Purging it also deletes its uploaded source unless another unfinished job uses it.
The first captioning job on a server with an empty model cache also downloads the Whisper weights. That download has
its own limit of 15 minutes and does not count against the transcription limit, which scales with the video's length.
A job past the download limit fails with `the speech model is still downloading; try again in a few minutes`, and the
download goes on, so the next job uses it.
The finished video is at most the plan's `max_video_seconds` (free 60 s, pro 600 s, business 1800 s), the same cap
as generated videos: whatever remains after the cuts is trimmed from the end (an edit-list removal with reason
`length`). The source itself may be longer, up to `max_upload_seconds`, because the cuts usually shorten it.

`timeline.json` records `before_duration_ms`, `after_duration_ms`, `removed_duration_ms`, `cut_list` (EDL segments and removals), and re-timed captions. To inspect indexed source words or delete words into a frame-synced child job, use `GET /v1/transcript-cuts/fillers`, `GET /v1/jobs/{job_id}/transcript`, `POST /v1/jobs/{job_id}/transcript/cuts/preview`, and `POST /v1/jobs/{job_id}/transcript/cuts`.

Responses: `202` — `JobOut` for the queued job; `404` — unknown upload; `409` — upload not `ready`;
`422` — validation error.

```bash
curl -s -X POST "$BASE/v1/jobs" \
  -H "Authorization: Bearer $KEY" \
  -H "Idempotency-Key: $(uuidgen)" \
  -H "Content-Type: application/json" \
  -d '{"topic": "Three ways octopuses escape predators", "template": "bold"}'
```

Pick a voice and speed (see `GET /v1/voices`):

```bash
curl -s -X POST "$BASE/v1/jobs" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"topic": "How tides work", "voice": "bf_emma", "speed": 1.2}'
```

Pick a caption style and your own font (see `GET /v1/caption-styles`, `POST /v1/caption-fonts`):

```bash
curl -s -X POST "$BASE/v1/jobs" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d "{\"topic\": \"How tides work\", \"caption_style\": \"neon\", \"caption_font\": \"$FONT_ID\"}"
```

Narrate your own script:

```bash
curl -s -X POST "$BASE/v1/jobs" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"topic": "How tides work", "script": "The moon pulls on the ocean. That pull makes a bulge of water."}'
```

#### Script markup

The narration is the script word for word, minus the markup below.

| Markup | Effect |
|---|---|
| Blank line | Starts a new scene. Each scene gets one visual and may hold several sentences; the visual changes when the next scene starts speaking. A script with no blank line keeps one scene (and one visual) per sentence |
| `[a note]` | Steers that scene's visual: it is the stock-footage search term or the AI image prompt. Never spoken and never captioned. Several notes in one scene are joined with `; ` (200 characters at most). In a script with no blank line, the note applies to every sentence |
| `<break 1s>`, `<break 0.5s>`, `<break 500ms>` | Adds that much silence to the narration at that point (more than 0, at most 5 s each). No caption shows during the silence; a break in mid-sentence splits it into two narration lines. A break before the first word delays the narration; one after the last word holds the final visual |

`422` for: a `[` never closed or a `]` with no `[` (a note cannot span a blank line), an empty `[]`, a `<break`
with a value other than seconds/milliseconds (`<break 1 sec>`, `<break>`), a break of 0 or over 5 s, and a scene
with no words once notes and breaks are removed. The `detail` names the scene. Text like `3 < 5` is not markup.

```bash
curl -s -X POST "$BASE/v1/jobs" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d @- <<'JSON'
{"topic": "How tides work", "script": "[ocean waves at sunset] The moon pulls on the ocean.\n\n[earth from space] As Earth turns, coasts pass through the bulge. <break 1s> Then the water drops away.\n\n[beach at low tide] So the tide rises and falls twice a day."}
JSON
```

Caption an uploaded video (see `POST /v1/uploads` for getting `UPLOAD_ID`):

```bash
curl -s -X POST "$BASE/v1/jobs" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d "{\"source_upload_id\": \"$UPLOAD_ID\", \"captions\": {\"style\": \"highlight\", \"zoom\": true}}"
```

### `POST /v1/jobs/estimate`

Validate a `JobCreate` request (same request body as `POST /v1/jobs`) and return quota availability, expected duration,
and provider cost estimates without creating a job, charging quota, or calling external providers.

Parameters: `Authorization` header. Request body (`application/json`, required): `JobCreate`.

Responses: `200` — `{resolved, quota, duration, cost}` where:
- `resolved` reports the resolved `kind`, `template`, `pipeline`, `visuals`, `voice`, `speed`, `preset`, `brand_kit`, and `channel`.
- `quota` reports `plan`, `allowed`, `reason`, `retry_after_s`, `render_seconds_used`, `monthly_render_seconds`, `render_seconds_remaining`, `jobs_running`, `max_concurrent_jobs`, and `max_video_seconds`.
- `duration` reports `expected_seconds` (derived from the script word count + template pacing/pauses, upload duration, or plan-clamped `ESTIMATED_VIDEO_SECONDS`), `scenes` (when known), and `basis`.
- `cost` reports `estimated_usd` (derived from server pricing config; `null` with `reason` whenever unit pricing is not configured or scene count is unknown), `max_usd` (sum of configured caps when bounded), `reason`, and per-component `breakdown`.

Errors: `401` without a valid key; `404` for an unknown or another tenant's preset, brand kit, channel, font, or upload; `409` if a referenced upload is not `ready`; `422` for validation errors.

```bash
curl -s -X POST "$BASE/v1/jobs/estimate" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"topic": "How tides work", "visuals": "stock"}'
```

### `POST /v1/scripts`

The narration a topic job would speak, without starting a job. Nothing is stored. The dashboard's **Voicebox on
this computer** mode uses it: the browser sends `text` to the user's own Voicebox, uploads the speech
(`POST /v1/uploads`, an audio file), then starts the job with `voiceover_upload_id` (see docs/VOICEBOX.md).
Writing a topic calls the paid script model, so it counts against the plan's monthly script and research budget
(see "Monthly LLM budget" below). Your own `script` makes no model call and is not counted. Rate-limited in the
`llm` tier, stricter than writes.

Request body (`application/json`, required):

| Field | Type | Required | Constraints / default |
|---|---|---|---|
| `topic` | string | yes | 3–500 characters. Without `script`, the server's script writer (`VS_SCRIPT_PROVIDER`) writes the script for it |
| `script` | string | no | At most 5000 characters, same markup and checks as `POST /v1/jobs` `script`. Returned as the words to speak: `[notes]` and `<break>` marks removed |

Response `200`:

| Field | Type | Meaning |
|---|---|---|
| `title` | string | The video title |
| `text` | string | The words to narrate: `sentences` joined with spaces |
| `sentences` | string[] | One entry per narration line |
| `provider` | string | `custom` for your script, else the script writer's name (`deterministic`, `openrouter`, `openai_compatible`) |

Errors: `401` without a valid key; `422` for a bad `topic`/`script`, or a medical topic or script (a voiceover
is not fact-checked, so it is refused here as the job would be; operators can turn this off with
`VS_RESEARCH=off`); `429` over the rate limit or the plan's monthly script and research budget (`Retry-After` is set
to the seconds until the next billing period); `503` when the script writer fails (the reason is logged, not
returned). A failed call still counts against the budget.

```bash
curl -s -X POST "$BASE/v1/scripts" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"topic": "How tides work"}'
# {"title": "How tides work", "text": "...", "sentences": ["...", "..."], "provider": "openrouter"}
```

### `POST /v1/drafts`

Write a script without rendering, so it can be reviewed and edited first. Nothing is charged until
`POST /v1/drafts/{id}/render`. Rate-limited as a write. A tenant can hold 500 drafts.

Request body (`application/json`, required):

| Field | Type | Required | Constraints / default |
|---|---|---|---|
| `topic` | string | yes | 3–500 characters. Without `script`, the server's script writer writes the script for it |
| `script` | string | no | Your own script, at most 5000 characters, same markup and checks as `POST /v1/jobs` `script` |
| `style` | string | no | `listicle`, `story`, `how-to`, `news` or `motivational`. Only without `script` |

Response `201`: a draft.

| Field | Type | Meaning |
|---|---|---|
| `id` | uuid | The draft |
| `topic` | string | The topic it was made from |
| `title` | string | The video title; the job's topic when rendered |
| `script` | string | The text to narrate, in script markup: one scene per blank line, a `[note]` steers that scene's visual |
| `style` | string or null | The requested style |
| `provider` | string | `custom` for your script, else the script writer's name |
| `job_id` | uuid or null | The draft's job, once rendered |
| `created_at`, `updated_at` | datetime | |

Errors: `401` without a valid key; `422` for a bad field, `style` with `script`, or a medical topic or script
(a draft is an editable script and is not fact-checked; start the video with `POST /v1/jobs` and a topic so it is
researched; operators can turn this off with `VS_RESEARCH=off`); `429` at the draft limit or over the write rate
limit; `503` when the script writer fails (the reason is logged, not returned).

```bash
curl -s -X POST "$BASE/v1/drafts" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"topic": "How tides work", "style": "how-to"}'
```

### `GET /v1/drafts`

Your drafts, newest first. Query: `limit` (1–100, default 50). Response `200`: a list of drafts.

### `GET /v1/drafts/{draft_id}`

One draft. Errors: `404` when it does not exist or belongs to another tenant.

### `PATCH /v1/drafts/{draft_id}`

Edit `title` (3–500 characters) or `script` (same rules as above). Give at least one. Response `200`: the draft.

Errors: `404` as above; `409` once the draft has a queued, running or finished job; `422` for a bad field or a
medical title or script.

### `DELETE /v1/drafts/{draft_id}`

Delete the draft. A job already made from it stays. Response `204`. Errors: `404` as above.

### `POST /v1/drafts/{draft_id}/render`

Start the draft's job; this is when quota is charged. The video narrates the draft's `script` exactly, under its
`title`. Body (optional fields, same meaning as `POST /v1/jobs`): `template`, `transition`, `effects`, `voice`,
`speed`, `visuals`, `caption_style`, `caption_font`, `caption_emoji`. Send `{}` for the defaults.

Response `202`: the job, as in `POST /v1/jobs`. A draft has one job at a time: if that job fails or is cancelled,
edit the draft if needed and render again.

Errors: `404` as above; `409` when the draft already has a queued, running or finished job (the message names it);
`422` for a bad option or a medical draft; `429` over your plan's quota or the rate limit; `503` when the job queue
is down.

### `GET /v1/jobs`

List your jobs, newest first.

Parameters: `Authorization` header; query `limit` (integer, 1–100, default 20);
query `before` (ISO 8601 date-time, e.g. `2025-01-15T00:00:00Z`) — only jobs created
before this instant. Page by passing the oldest `created_at` on the current page.
Optional query `quarantined` (boolean) filters to only dead-letter quarantined jobs
(`true`) or non-quarantined jobs (`false`). Optional query `status` (`queued`,
`running`, `succeeded`, `failed`, or `cancelled`) filters to jobs in that status (used by
Zapier's `performList` trigger fallback).

Responses: `200` — array of `JobOut`; `422` — validation error.

```bash
curl -s -H "Authorization: Bearer $KEY" "$BASE/v1/jobs?limit=50"
```

### `GET /v1/jobs/dead-letter`

List this tenant's poison-pill jobs currently quarantined in the dead-letter state after
exhausting `max_attempts()` due to worker crashes, newest first.

Parameters: `Authorization` header; query `limit` (integer, 1–100, default 20);
query `before` (ISO 8601 date-time) — only jobs created before this instant.

Responses: `200` — array of `JobOut` (each with `quarantined: true` and `quarantine` metadata);
`422` — validation error.

```bash
curl -s -H "Authorization: Bearer $KEY" "$BASE/v1/jobs/dead-letter?limit=20"
```

### `GET /v1/jobs/dead-letter/{job_id}`

Inspect one quarantined dead-letter job owned by the authenticated tenant.

Parameters: `Authorization` header; path `job_id` (string, uuid).

Responses: `200` — `JobOut`; `404` — job not found, owned by another tenant, or not quarantined;
`422` — validation error.

```bash
curl -s -H "Authorization: Bearer $KEY" "$BASE/v1/jobs/dead-letter/$JOB_ID"
```

### `GET /v1/analytics`

Aggregate usage and synced per-post engagement over the trailing window. Includes job render totals plus `posts`,
`post_totals`, `by_platform` (`youtube`, `tiktok`, `instagram`), and `post_daily` from synced platform analytics.

Parameters: `Authorization` header; query `days` (integer, 1–365, default 30).

Responses: `200` — a JSON object of aggregate counters for the window (its keys are
server-defined); `422` — validation error.

```bash
curl -s -H "Authorization: Bearer $KEY" "$BASE/v1/analytics?days=7"
```

### `GET /v1/analytics/posts`

Per-post views, watch time, average watch duration, likes, comments, shares, engagement rate, and honest CTR
(computed strictly from real impression-backed rows; `null` when impressions are absent) across YouTube, TikTok,
and Instagram.

Parameters: `Authorization` header; query `days` (integer, 1–365, default 30), optional `platform`
(`youtube`, `tiktok`, or `instagram`).

Responses: `200` — `window_days`, `platform`, `posts`, `totals`, `by_platform`, `daily`; `422` — validation error.

### `GET /v1/analytics/posts/{publication_id}`

Aggregated and daily metrics for one published post owned by the caller's tenant. Another tenant's publication
returns `404`.

Parameters: `Authorization` header; path `publication_id` (UUID); query `days` (integer, 1–365, default 30).

Responses: `200` — publication metadata, `totals`, and `daily` snapshot rows; `404` — publication not found.

### `POST /v1/analytics/posts/sync`

Pull daily post metrics from YouTube Analytics API v2, TikTok, or Instagram using the tenant's own sealed OAuth
credentials (`ChannelProfile` / `ChannelPlatformAccount`). Idempotently upserts daily snapshots without
double-counting or modifying manual observations. Requires explicit approval (`approve_live_pull: true`) before
calling external platform APIs, or `dry_run: true` to preview eligible targets without making network requests.

Body: `{"days": 30, "start_date": "YYYY-MM-DD", "end_date": "YYYY-MM-DD", "platform": "youtube|tiktok|instagram", "publication_id": "<uuid>", "approve_live_pull": true, "dry_run": false, "partial_ok": true}`.

Responses: `200` — sync summary and per-publication `outcomes`; `404` — publication not found (including cross-tenant);
`422` — missing approval or invalid date window; `501` — platform credentials not configured (when `partial_ok: false`);
`502` — upstream platform error (when `partial_ok: false`, secrets scrubbed).

### `GET /v1/analytics/youtube`

List stored job-linked YouTube Analytics v2 snapshots for the authenticated tenant alongside strictly separated
`shorts` and `long_form` rollups, `schema_version`, and canonical `metric_definitions`.

Parameters: `Authorization` header; optional query `video_format` (`short` or `long_form`), `job_id` (UUID),
`publication_id` (UUID), `channel_profile_id` (UUID), `period_start` (`YYYY-MM-DD`), `period_end` (`YYYY-MM-DD`),
`limit` (1–500, default 100).

Responses: `200` — `count`, `records`, separated `summary` (`shorts` and `long_form`), `schema_version`,
`metric_definitions`; `422` — invalid filter or date range.

### `GET /v1/analytics/youtube/summary`

Strictly separated Shorts vs long-form YouTube Analytics rollups for the authenticated tenant. Shorts never carry
thumbnail impressions or CTR (`null`); long-form reports impression-weighted CTR only across genuine positive-impression
records reported directly by YouTube.

Parameters: `Authorization` header; optional query `channel_profile_id` (UUID), `period_start` (`YYYY-MM-DD`),
`period_end` (`YYYY-MM-DD`).

Responses: `200` — `tenant_id`, `shorts`, `long_form`, `schema_version`, `metric_definitions`; `422` — invalid date range.

### `GET /v1/analytics/youtube/definitions`

Canonical metric definitions (`views`, `watch_time_minutes`, `avg_view_duration_seconds`, `avg_view_percentage`,
`subscribers_gained`, `subscribers_lost`, `likes`, `comments`, `shares`, `impressions`, `impressions_ctr`,
`audience_watch_ratio`, `relative_retention_performance`) and `schema_version` (`youtube_analytics.v1`).

Parameters: `Authorization` header.

Responses: `200` — `schema_version` and `metric_definitions`.

### `GET /v1/analytics/youtube/jobs/{job_id}`

All stored YouTube Analytics snapshots tied to one tenant-owned production `Job`, with retention curves (where
available), period, retrieval timestamp, metric definitions, and separated `summary`. Another tenant's or unknown
`job_id` returns `404`.

Parameters: `Authorization` header; path `job_id` (UUID).

Responses: `200` — `job_id`, `count`, `records`, `summary`, `schema_version`, `metric_definitions`; `404` — job not found.

### `GET /v1/analytics/youtube/records/{record_id}`

Single stored YouTube Analytics snapshot owned by the authenticated tenant, including full `retention_curve`
(`elapsed_ratio`, `audience_watch_ratio`, `relative_retention_performance`) when available, `period_start`, `period_end`,
UTC `retrieved_at`, `schema_version`, and `metric_definitions`. Another tenant's or unknown `record_id` returns `404`.

Parameters: `Authorization` header; path `record_id` (UUID).

Responses: `200` — stored record; `404` — record not found.

### `POST /v1/analytics/youtube/ingest`

Idempotently ingest per-video YouTube Analytics v2 metrics (`views`, `estimatedMinutesWatched`, `averageViewDuration`,
`averageViewPercentage`, `subscribersGained`, `subscribersLost`, `likes`, `comments`, `shares`, plus long-form-only
`videoThumbnailImpressions` / `videoThumbnailImpressionsClickRate`) and optional `elapsedVideoTimeRatio` retention
curves tied to tenant-owned YouTube `Publication` and `Job` records. Re-ingesting the same
`(tenant_id, external_video_id, period_start, period_end)` window updates metrics and `retrieved_at` in-place while
preserving `record_id`. Requires `approve_live_pull: true` before calling YouTube Analytics API v2, or `dry_run: true`
to preview resolved targets and format classification without external network calls.

Body: `{"days": 28, "start_date": "YYYY-MM-DD", "end_date": "YYYY-MM-DD", "publication_id": "<uuid>", "job_id": "<uuid>", "channel_profile_id": "<uuid>", "include_retention": true, "approve_live_pull": true, "dry_run": false, "partial_ok": true}`.

Responses: `200` — ingestion counts, `targets` (dry-run) or `outcomes` + `records` + separated `summary`,
`schema_version`, and `metric_definitions`; `404` — unknown or cross-tenant `publication_id`/`job_id`/`channel_profile_id`;
`422` — missing approval, non-YouTube publication, or invalid date range; `501` — channel OAuth credential not
configured (when `partial_ok: false`); `502`/`503` — upstream YouTube Analytics error (when `partial_ok: false`, OAuth
tokens scrubbed).

### `GET /v1/analytics/retention/definitions`

Canonical metric definitions (`audience_watch_ratio`, `relative_retention_performance`, `hook_retention`,
`opening_segment_retention`, `timeline_event_retention`) and schema versions (`retention_timeline.v1`,
`retention_format_spec.v1`).

Parameters: `Authorization` header.

Responses: `200` — `schema_version`, `format_spec_schema_version`, and `metric_definitions`.

### `GET /v1/analytics/retention/format-specs`

List this tenant's configured per-format retention window specifications (`format_key`, `hook_window_s`,
optional `opening_segment_window_s`, `description`, `spec_metadata`). Hook windows are always per-format settings
in the format spec, never hardcoded constants.

Parameters: `Authorization` header.

Responses: `200` — `count`, `format_specs`, `spec_version`.

### `PUT /v1/analytics/retention/format-specs/{format_key}`

Create or update a tenant-owned per-format retention window spec.

Parameters: `Authorization` header; path `format_key` (`^[a-z0-9][a-z0-9_-]{0,63}$`).
Body: `{"hook_window_s": 3.0, "opening_segment_window_s": 10.0, "description": "...", "spec_metadata": {}}`.

Responses: `200` — stored format spec; `422` — invalid `format_key`, `hook_window_s <= 0`, or `opening_segment_window_s < hook_window_s`.

### `GET /v1/analytics/retention/format-specs/{format_key}`

Inspect one tenant-owned per-format retention window spec. Another tenant's or unknown `format_key` returns `404`.

Parameters: `Authorization` header; path `format_key`.

Responses: `200` — stored format spec; `404` — format spec not found.

### `DELETE /v1/analytics/retention/format-specs/{format_key}`

Delete one tenant-owned per-format retention window spec. Another tenant's or unknown `format_key` returns `404`.

Parameters: `Authorization` header; path `format_key`.

Responses: `204` — deleted; `404` — format spec not found.

### `POST /v1/analytics/retention/timeline/map`

Deterministically map authorized retention points (from a stored VS-12-007 `youtube_analytics_record_id` or an
authorized offline payload) onto timeline events (from a tenant-owned `job_id`'s `director/09_timing.json` shots or
`timeline.json` scenes, an inline `timeline`, or explicit `timeline_events`) using a per-format `hook_window_s`
resolved from `format_spec`, saved `format_key`, or tenant-scoped `intel_format_spec_id`. Points with negative time
or time beyond `video_duration_ms` are rejected (`422`). A missing or empty retention curve is stored explicitly as
`retention_status: "unavailable"` with `null` ratios and zero stored point rows — never zero-filled — while still
persisting UTC `retrieved_at` and `metric_definitions`.

Parameters: `Authorization` header.
Body: `{"youtube_analytics_record_id": "<uuid>", "job_id": "<uuid>", "publication_id": "<uuid>", "external_video_id": "<id>", "format_key": "short", "format_spec": {...}, "intel_format_spec_id": "<id>", "timeline": {...}, "timeline_events": [...], "video_duration_ms": 30000, "retention_curve": [...]|null, "retrieved_at": "<iso8601>", "period_start": "YYYY-MM-DD", "period_end": "YYYY-MM-DD", "source": "youtube_analytics_v2"}`.

Responses: `200` — stored mapped snapshot with `hook_summary`, `opening_segment_summary`, `event_summaries`,
`mapped_points`, `retrieved_at`, and `metric_definitions`; `404` — unknown or cross-tenant resource; `422` — missing
format spec `hook_window_s`, invalid timeline, or retention point beyond video duration.

### `GET /v1/analytics/retention/timeline`

List stored retention-at-timeline-events snapshots for the authenticated tenant.

Parameters: `Authorization` header; optional query `job_id`, `publication_id`, `format_key`,
`retention_status` (`available` or `unavailable`), `external_video_id`, `limit` (`1..500`, default `100`).

Responses: `200` — `count`, `snapshots`, `schema_version`, `metric_definitions`.

### `GET /v1/analytics/retention/timeline/jobs/{job_id}`

List retention-at-timeline-events snapshots linked to one tenant-owned production `Job`. Another tenant's or unknown
`job_id` returns `404`.

Parameters: `Authorization` header; path `job_id` (UUID).

Responses: `200` — `job_id`, `count`, `snapshots`, `schema_version`, `metric_definitions`; `404` — job not found.

### `GET /v1/analytics/retention/timeline/{snapshot_id}`

Inspect one tenant-owned retention timeline snapshot with its normalized stored points, retrieval time, per-format
spec, event summaries, and metric definitions. Another tenant's or unknown `snapshot_id` returns `404`.

Parameters: `Authorization` header; path `snapshot_id` (UUID).

Responses: `200` — stored snapshot; `404` — snapshot not found.

### `DELETE /v1/analytics/retention/timeline/{snapshot_id}`

Delete one tenant-owned retention timeline snapshot and cascade-delete its stored points. Another tenant's or unknown
`snapshot_id` returns `404`.

Parameters: `Authorization` header; path `snapshot_id` (UUID).

Responses: `204` — deleted; `404` — snapshot not found.

### `GET /v1/account`

The caller's tenant, plan limits and usage in the current billing period (the CLI dashboard shows it as quota
bars). Usage is derived from the jobs table, the same source admission control uses.

Parameters: `Authorization` header.

Responses: `200` — `{"tenant_id", "name", "plan", "limits": {"monthly_render_seconds", "max_concurrent_jobs",
"max_video_seconds", "max_upload_bytes", "max_upload_seconds", "max_upload_storage_bytes"}, "usage": {"period_start", "period_end", "render_seconds_used", "jobs_running"}}`
(dates are ISO `YYYY-MM-DD`; `period_end` is the first day of the next period).

```bash
curl -s -H "Authorization: Bearer $KEY" "$BASE/v1/account"
```

### `GET /v1/account/spend`

Unified monthly USD spend summary for the authenticated tenant, aggregating persistent provider
reservations (`entry_kind="provider"`), conversational agent LLM calls (`entry_kind="agent"`), and
priced Studio usage (`entry_kind="studio"` plus raw `studio_usage` quantities) against the plan's
configured monthly USD spend cap (`VS_SPEND_CAP_<PLAN>_MONTHLY_USD`, controlled by
`VS_SPEND_CAP_MODE=warn|enforce`), plus synchronous CPU subprocess concurrency
(`compute_quota.active_cpu_ops` vs `compute_quota.max_concurrent_cpu_ops`). When a plan cap or
Studio unit rate is not configured on the server, the corresponding USD field is `null` with an
explanatory `reason`.

Parameters: `Authorization` header; optional query `month` (`YYYY-MM`, UTC; default current month).

Responses: `200` — `{"tenant_id", "plan", "month", "period_start", "period_end", "enforcement_mode",
"cap", "totals", "sources": {"provider", "agent", "studio"}, "compute_quota"}`; `422` — invalid
`month`. Paid endpoints reject over-cap requests in `enforce` mode with `429` (`error.code`:
`"quota_exceeded"`) and `Retry-After`. Synchronous heavy-subprocess endpoints (`POST /v1/model3d/eval`,
`POST /v1/model3d/shot`) reject requests above `max_concurrent_cpu_ops` with `429` (`error.code`:
`"concurrency_limit_reached"`) and `Retry-After`.

```bash
curl -s -H "Authorization: Bearer $KEY" "$BASE/v1/account/spend"
```

### `POST /v1/clips/suggest`

Pick the best clip windows from a long video's transcript. Each clip carries a `title`, a `score`, the
`reasons` it was picked and a `virality` breakdown: `total`, `shareability`, `hook_strength`,
`story_quality` and `emotional_impact`, each 0-100 and computed from the transcript text alone.
The call is synchronous and spends no provider money.

Body: exactly one of `srt` (SubRip text) or `segments` (`start_ms`, `end_ms`, `text`); `min_seconds` and
`max_seconds` (15-300, default 20 and 60); `count` (1-20, default 5).

Responses: `200` — `{"clips": [...]}`; `422` — both or neither source, `min_seconds` above `max_seconds`, or out of range.

```bash
curl -s -X POST "$BASE/v1/clips/suggest" -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"srt": "1\n00:00:00,000 --> 00:00:30,000\nHello there", "count": 3}'
```

### `POST /v1/clips`

Turn an uploaded long-form video (`POST /v1/uploads`) into `N` child jobs, each rendering one vertical (`1080x1920@30fps` H.264 + AAC) captioned Short with burned-in word-highlighted captions, shifted `captions.srt`, `timeline.json`, and `verify.json`. Each clip carries its `score`, `reasons`, `title`, and `virality` breakdown from `clips.py`, sorted strictly by score descending.

Quota counts render seconds of the **produced clips** (not the source video's duration). Long-source plan limits apply (`free`: 15 min / 900 s, `pro`: 60 min / 3600 s, `business`: 180 min / 10800 s) — a 60-minute source on the `free` plan is rejected with `429`.

Body: `upload_id` (required ready video upload UUID), `count` (1–20, default 5), `min_seconds` (15–300, default 15), `max_seconds` (15–300, default 60), optional `srt` or `segments` (at most one; omitted transcribes the uploaded video's audio), optional `caption_style` (from `GET /v1/caption-styles`), `language`, and `name`.

Responses: `202` — `MagicClipsBatchOut` (`batch_id`, `upload_id`, `name`, `source_duration_ms`, `planned_render_seconds`, `clip_count`, `counts`, `progress`, `created_at`, `clips` sorted by score descending); `404` — upload missing or belongs to another tenant; `409` — upload is not `ready`; `422` — invalid parameters, non-video upload, or no matching clip windows; `429` — source duration exceeds plan cap, concurrency/queue limit reached, per-clip cap exceeded, or monthly render quota exceeded (`Retry-After` set when applicable).

Each returned clip has a `job_id` compatible with `GET /v1/jobs/{job_id}`, `GET /v1/jobs/{job_id}/files`, `GET /v1/jobs/{job_id}/events`, and `POST /v1/jobs/{job_id}/cancel`.

```bash
curl -s -X POST "$BASE/v1/clips" -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d "{\"upload_id\": \"$UPLOAD_ID\", \"count\": 3, \"min_seconds\": 15, \"max_seconds\": 45}"
```

### `GET /v1/clips`

List this tenant's Magic Clips child jobs sorted strictly by `score` descending (dashboard view).

Query parameters: optional `upload_id` (UUID), optional `batch_id` (UUID), `limit` (1–200, default 50).

Responses: `200` — `{"clips": [...], "total": <int>}`; `404` — specified `upload_id` or `batch_id` does not exist or belongs to another tenant.

```bash
curl -s -H "Authorization: Bearer $KEY" "$BASE/v1/clips?upload_id=$UPLOAD_ID&limit=20"
```

### `GET /v1/clips/{batch_id}`

Inspect one Magic Clips batch and its child Short jobs sorted strictly by `score` descending.

Responses: `200` — `MagicClipsBatchOut`; `404` — batch does not exist or belongs to another tenant.

```bash
curl -s -H "Authorization: Bearer $KEY" "$BASE/v1/clips/$BATCH_ID"
```

### `GET /v1/templates`

List the built-in templates plus the authenticated tenant's own custom templates usable by job, preset, and batch creation. Each entry's `id` is what `template` accepts in `POST /v1/jobs`, `POST /v1/batches`, and `POST /v1/presets`.

Each entry: `id`, `name`, `description`, `caption_style`, `voice`, `origin` (`"builtin"` or `"tenant"`), `preview_url` (`/v1/templates/{id}/preview.png`), `preview_sha256` (64-char SHA-256 hex), and `preview_dimensions` (`[540, 960]`). Built-in template voices: `bold`: `null` (server voice); `minimal`: `af_sky`; `karaoke`: `af_bella`; `calm`: `af_nicole`; `vintage-film`: `bm_george`; `vhs`: `am_puck`; `cinematic`: `am_michael`.

Parameters: `Authorization` header.

Responses: `200` — array of template catalog objects; `401` — unauthorized.

```bash
curl -s -H "Authorization: Bearer $KEY" "$BASE/v1/templates"
```

### `POST /v1/templates`

Create a tenant-owned custom video template and deterministically render its `540x960` PNG preview frame.

Body (`CustomTemplateCreate`): `id` (lowercase hyphenated slug, 1–96 chars, must not collide with built-in templates), `name` (1–64), `description` (1–280), optional `caption_style` (`CaptionStyle`), `motion_pattern` (1–4 motions), `words_per_caption` (2–6), `tts_words_per_minute` (130–200), `tail_ms` (300–1500), `transition` (`Xfade`), `voice` (Kokoro voice id), `effects` (`EffectsSpec`).

Responses: `201` — template detail object with `origin: "tenant"` and preview metadata; `409` — custom template id already exists for this tenant; `422` — built-in id collision or validation error.

### `GET /v1/templates/{template_id}`

Fetch one built-in or tenant-owned custom template with full configuration and preview metadata. Another tenant's custom template returns `404`.

Responses: `200` — template detail object; `404` — template not found.

### `PATCH /v1/templates/{template_id}`

Update a tenant-owned custom template and regenerate its PNG preview frame. Built-in templates cannot be modified (`422`); another tenant's or unknown custom template returns `404`.

Responses: `200` — updated template detail object; `404` — template not found; `422` — built-in template or invalid update.

### `DELETE /v1/templates/{template_id}`

Delete a tenant-owned custom template and its preview frame. Jobs already queued from it keep their immutable template snapshot. Built-in templates, unknown ids, and another tenant's custom templates return `404`.

Responses: `200` — the deleted template detail object; `404` — template not found.

### `GET /v1/templates/{template_id}/preview.png`

Serve the verified `540x960` PNG preview frame (`image/png`) for a built-in template or the authenticated tenant's own custom template. Another tenant's custom template, a missing template, or a tampered preview returns `404`.

Responses: `200` — `image/png`; `404` — template preview not found.

### `GET /v1/transitions`

The names `transition` accepts in `POST /v1/jobs`. Each entry: `id`, `name` (a label), `kind`: `template`
(`auto`), `none`, `pack` (FilmFusion pack transitions; need the pack and `effects: true`) or `xfade` (plain
ffmpeg transitions, always available).

Parameters: `Authorization` header.

Responses: `200` — array of transition objects.

```bash
curl -s -H "Authorization: Bearer $KEY" "$BASE/v1/transitions"
curl -s -X POST -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" "$BASE/v1/jobs" \
  -d '{"topic": "How tides work", "transition": "circleopen", "effects": false}'
```

### `GET /v1/catalog/models`

The AI video models and engines, in plain words, for the gallery and the agent. Each entry: `id`, `name`, `vendor`,
`kind` (`ai-video` or `engine`), `wired` and `strengths`. `wired: true` means this server's code can call the model
today (the AI-video providers, or the FilmFusion effects pack); `wired: false` means it cannot make a video here yet.
Keys and server settings still decide whether a wired model runs on a given server.

The catalog is the same for every key and holds no tenant data.

Parameters: `Authorization` header.

Responses: `200` — array of model objects; `401` — missing or unknown key.

```bash
curl -s -H "Authorization: Bearer $KEY" "$BASE/v1/catalog/models"
```

### `GET /v1/catalog/types`

The video types, each made from real built-in templates (see `GET /v1/templates`). Each entry: `id`, `name`,
`description`, `templates` (template ids) and `default_template` (the first of them).

Parameters: `Authorization` header.

Responses: `200` — array of type objects; `401` — missing or unknown key.

```bash
curl -s -H "Authorization: Bearer $KEY" "$BASE/v1/catalog/types"
```

### `GET /v1/catalog/types/{id}`

One video type: the same fields as `GET /v1/catalog/types`, with `templates` as `{id, name}` objects, plus:

- `references`: example clips of this type, newest first. Each: `id`, `model`, `type`, `prompt`, `cost_usd`,
  `created_at`, and `file` or `url`. The list is empty until real clips are added to the catalog; no sample is faked.
- `more_like_this`: clips of other types made with the same models as this type's clips, newest first (clips already
  in `references` are not repeated).

Parameters: `Authorization` header; `id` — a type id from `GET /v1/catalog/types`.

Responses: `200` — type object; `401` — missing or unknown key; `404` — no type with that id.

```bash
curl -s -H "Authorization: Bearer $KEY" "$BASE/v1/catalog/types/shorts"
```

### `POST /v1/catalog/types/{id}/make-like`

A ready-to-send prompt for a new video of this type, in plain words, with the type's default look. Send the prompt
to the agent, or make the video with `POST /v1/jobs` using the returned `template`.

Body (optional): `{"topic": string (max 500)}`. Without a topic the prompt says "your subject". Unknown fields are
`422`.

Responses: `200` — `{"type": id, "template": id, "prompt": string}`; `401` — missing or unknown key; `404` — no
type with that id; `422` — invalid body.

```bash
curl -s -X POST -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  "$BASE/v1/catalog/types/shorts/make-like" -d '{"topic": "how bees make honey"}'
```

The CLI shows the same catalog: `video-studio styles`, `video-studio styles show ID`, and
`video-studio styles make-like ID --topic "..."`.

### `GET /v1/visuals`

The per-job visuals choices, the one a job gets when it does not choose, and what each costs on this server. The
`ai` cost note is built from the server's own price settings (`VS_REPLICATE_IMAGE_PRICE_USD`,
`VS_REPLICATE_VIDEO_PRICE_USD`, `VS_REPLICATE_VIDEO_SCENES`, `VS_REPLICATE_MAX_USD_PER_JOB`, or the fal cap).

```json
{
  "default": "ai",
  "options": [
    {"id": "ai", "name": "AI images", "available": true,
     "cost_note": "paid: about $0.003 per AI image plus $0.05 per AI clip for the first 1 scene; capped at $0.25 a video"},
    {"id": "stock", "name": "Free stock", "available": true,
     "cost_note": "free: Pexels/Pixabay stock footage, no paid media calls"}
  ]
}
```

`available: false` on `ai` means the server has no AI media provider; a job that asks for it uses stock.

### `GET /v1/voices`

Narration voices available to the authenticated tenant are returned in one array, with a `provider` field.

- `kokoro` — installed on this server, read from its Kokoro voices file (`VS_KOKORO_VOICES`, the
  `voices-v1.0.bin` archive) at request time, not from a fixed list. None when the server narrates with espeak or
  the file is missing. The same for every tenant.
- `fish_audio` on a Fish server lists public entries from `VS_FISH_AUDIO_PUBLIC_VOICES`
  (a JSON object mapping reference IDs to display names) and this tenant's entries from
  `VS_FISH_AUDIO_TENANT_VOICES` (a JSON object mapping tenant UUIDs to the same kind of object).
  The operator records verified ownership. Both lists start empty. Each entry has an `id` of
  `fish:<reference_id>`, a `name`, and a `provider`. Omit `voice` to use `VS_FISH_AUDIO_VOICE`.
  With no configured default, the worker sends no reference. Reload the API and workers after changing these settings.
  Job creation and the worker both check the reference against their loaded records. Fish previews are unavailable.
- `voicebox` — the voice profiles on the tenant's own Voicebox server, when one is connected
  (`PUT /v1/integrations/voicebox`). Listed after the Kokoro voices. The list is cached per tenant for
  `VS_VOICEBOX_PROFILE_CACHE_S` (default 60 s) and dropped when the connection changes. When the Voicebox cannot be
  listed, the Kokoro voices are still returned and the response has an `X-Voicebox-Error` header with the reason.

Kokoro and Voicebox entries include `id` (pass as `voice`), `name`, `language`, `language_name`, `gender`, `provider` and `preview_url`.
Voicebox voices have `id` `voicebox:<profile id>`, the profile's own `language` code (also used as
`language_name`), an empty `gender` and `voice_type` (`preset`, `cloned` or `designed`). For Kokoro voices,
`language` is the espeak code sent to the engine and `gender` is `female`/`male`. Language and gender come from the Kokoro v1.0 voice-id convention
`<language><gender>_<name>` ([hexgrad/Kokoro-82M VOICES.md](https://huggingface.co/hexgrad/Kokoro-82M/blob/main/VOICES.md)):

| First letter | Language | `language` |
|---|---|---|
| `a` | American English | `en-us` |
| `b` | British English | `en-gb` |
| `e` | Spanish | `es` |
| `f` | French | `fr-fr` |
| `h` | Hindi | `hi` |
| `i` | Italian | `it` |
| `j` | Japanese | `ja` |
| `p` | Brazilian Portuguese | `pt-br` |
| `z` | Mandarin Chinese | `cmn` |

The second letter is `f` (female) or `m` (male). Ids that do not follow the convention are not listed.

Responses: `200` — array of voices; `401` — bad key; `503` — the voices file is unreadable.

```bash
curl -s -H "Authorization: Bearer $KEY" "$BASE/v1/voices"
```

### `GET /v1/voices/{voice_id}/preview`

A short WAV (`audio/wav`) of the voice reading one sample line in its language. Rendered by the Kokoro engine
on the first request for that voice (a few seconds), then served from `<VS_DATA_DIR>/voice-previews/`. The cache
holds only the fixed sample line, so it is shared by all tenants.

For a `voicebox:<profile id>` voice the sample is generated by the tenant's own Voicebox on first request and
cached under `<VS_DATA_DIR>/voice-previews/voicebox/<tenant id>/` for that tenant only (a new URL or token starts
a new cache entry).

Responses: `200` — WAV; `401` — bad key; `404` — voice not installed (always, on an espeak server), or a Voicebox
voice of a tenant with no connection or no such profile; `502` — the tenant's Voicebox failed (the message names
its host); `503` — the preview could not be rendered.

```bash
curl -s -H "Authorization: Bearer $KEY" -o heart.wav "$BASE/v1/voices/af_heart/preview"
```

## API keys

A tenant can hold several keys, so a key can be replaced without downtime: **rotate = create a new key, move your
clients to it, then revoke the old one.** Keys are named by their `id`; the server stores only a SHA-256 of each key,
so no route ever returns a stored key, its hash or part of it. A revoked key is refused with `401` on its next call.
Every key change writes an audit event (`api_key.created`, `api_key.revoked`) with the key id, never the key.

From the CLI: `video-studio keys list | create | revoke ID [--yes] [--confirm-self] | rotate [--yes]`. `rotate` creates
a key, checks it works, saves it to the CLI config the way `login` does, then revokes the old key with the new one.
It refuses when `VS_API_KEY` is set, since that variable overrides the config; then use `keys create` and `keys revoke`.
Operators on the server: `video-studio revoke-key KEY_ID` (no last-key check) and `video-studio create-key TENANT_ID`
(for a tenant that lost every key).

### `GET /v1/keys`

Every key of the caller's tenant, oldest first: `[{"id", "created_at", "revoked_at", "active", "current"}]`. `current`
is `true` for the key that made this request.

```bash
curl -s -H "Authorization: Bearer $KEY" "$BASE/v1/keys"
```

### `POST /v1/keys`

Creates a key for the caller's tenant. Answers `201` with the same fields plus `api_key`, the raw key. It is shown only
in this response, so store it. `409` when the tenant already has 20 active keys; revoke one first.

```bash
curl -s -X POST -H "Authorization: Bearer $KEY" "$BASE/v1/keys"
```

### `POST /v1/keys/{key_id}/revoke`

Revokes one key at once and answers `200` with the key (`active: false`, `revoked_at` set). Revoking a key that is
already revoked changes nothing and answers the same. `404` for another tenant's key or an unknown id. `409` when
`key_id` is the key this request uses, unless `?confirm_self=true` (so a client cannot lock itself out by mistake), and
`409` when it is the tenant's last active key (create another first, or rotate it with `POST /v1/keys/{key_id}/rotate`).

```bash
curl -s -X POST -H "Authorization: Bearer $NEW_KEY" "$BASE/v1/keys/$OLD_KEY_ID/revoke"
```

### `POST /v1/keys/{key_id}/rotate`

Replaces `key_id` atomically: revokes `key_id` at once and answers `201` with a newly created key (`api_key` is the raw
key, shown only in this response). Works even on the tenant's only active key or when the tenant is at the 20-active-key
cap. `404` for another tenant's key or an unknown id. `409` when `key_id` is already revoked.

```bash
curl -s -X POST -H "Authorization: Bearer $KEY" "$BASE/v1/keys/$OLD_KEY_ID/rotate"
```

## Webhooks

Pass `webhook_url` to `POST /v1/jobs` to be called when that job reaches `succeeded`, `failed` or `cancelled`, instead
of polling. Create the signing secret once with `POST /v1/webhooks/secret`.

Each delivery is a `POST` with a JSON body:

```json
{
  "id": "<delivery id>",
  "event": "job.succeeded",
  "job": {
    "id": "<job id>", "status": "succeeded", "topic": "How tides work", "template": "bold", "error": null,
    "duration_ms": 41230, "created_at": "...", "finished_at": "...",
    "url": "https://<your server>/v1/jobs/<job id>", "files_url": "https://<your server>/v1/jobs/<job id>/files"
  }
}
```

Headers: `X-VS-Event` (`job.succeeded`, `job.failed`, `job.cancelled`, or opt-in `job.stage`), `X-VS-Delivery` (the delivery id, the same on
every retry) and `X-VS-Signature`.

**Opt-in stage webhooks (`job.stage`):** off by default so existing receivers only see terminal callbacks. Opt in per
API key (`PUT /v1/webhooks/config` with `{"key_stage_events": true}`), per tenant webhook config
(`{"stage_events": true}`), or per job (`POST /v1/jobs` with `"webhook_events": ["job.stage"]`). Pass
`"webhook_events": ["job.terminal"]` on a job to keep terminal-only delivery when key or tenant stage webhooks are on.
Each stage transition sends a signed `POST` with `X-VS-Event: job.stage` through the same SSRF-checked, retried path:

```json
{
  "id": "<delivery id>",
  "event": "job.stage",
  "stage": "media",
  "progress": 0.12,
  "detail": "fetching visuals",
  "timestamp": "...",
  "job": {
    "id": "<job id>", "status": "running", "stage": "media", "progress": 0.12, "detail": "fetching visuals",
    "topic": "How tides work", "template": "bold", "created_at": "...",
    "url": "https://<your server>/v1/jobs/<job id>",
    "events_url": "https://<your server>/v1/jobs/<job id>/events"
  }
}
```

**Verify the signature** on the raw body. `X-VS-Signature` is `t=<unix seconds>,v1=<hex>`, where `v1` is
HMAC-SHA256 with your secret over `<t>.<raw body>`. Refuse a `t` older than 5 minutes.

```python
import hashlib, hmac, time


def verified(secret: str, header: str, raw_body: bytes) -> bool:
    fields = dict(part.split("=", 1) for part in header.split(","))
    mac = hmac.new(secret.encode(), fields["t"].encode() + b"." + raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(mac, fields["v1"]) and time.time() - int(fields["t"]) < 300
```

**Answer with any 2xx within 10 seconds.** Anything else is a failure, including a redirect: redirects are not
followed. After a failure the delivery is sent again after 30 s, 2 min, 10 min, 1 h and 6 h (6 attempts), then it is
marked `failed`. A host that resolves to a non-public address when sending is refused and not retried. Delivery is
at-least-once, so dedupe on `X-VS-Delivery`. A sweep runs every 10 s, so a call arrives up to about 10 s after the job
ends. Only `POST /v1/jobs` takes a `webhook_url`; batches, draft renders, edits and exports do not.

### `POST /v1/webhooks/secret`

Creates the tenant's signing secret, or replaces it. The old secret stops at once, including for retries of earlier
jobs. Answers `201` with `{"secret": "whsec_...", "created_at": "..."}`. The secret is shown only here, so store it. It
is stored encrypted; changing the server's `VS_SIGNING_SECRET` makes it unreadable, deliveries then fail with
`signing secret unavailable` (never sent unsigned) until you create a new one. `503` when the server has no
`VS_SIGNING_SECRET`.

### `GET /v1/webhooks/secret`

`{"configured": true, "created_at": "..."}`. Never returns the secret.

### `GET /v1/webhooks/config`

Returns opt-in stage webhook settings for the tenant and the authenticating API key:
`{"configured": bool, "stage_events": bool, "key_stage_events": bool}`. Both flags default to `false`.

### `PUT /v1/webhooks/config`

Body: `{"stage_events": bool?, "key_stage_events": bool?}` (provide at least one; `422` otherwise).
Setting `stage_events` updates the tenant-wide webhook default and requires a signing secret first (`422` without one).
Setting `key_stage_events` toggles stage webhook opt-in for the authenticating API key only. Returns the updated
config object.

### `GET /v1/jobs/{job_id}/webhook`

The delivery state of one job: `id`, `job_id`, `url`, `stage_events`, `status` (`pending`, `delivered`, `failed`), `attempts`,
`next_attempt_at` (only while `pending`), `last_status_code`, `last_error` (a fixed phrase such as `timed out` or
`non-2xx response`) and `delivered_at`. `404` for a job with no webhook and for another tenant's job.

## Automation integrations (Zapier, Make, n8n)

REST Hook subscriptions and schema-validated connector definitions for Zapier, Make, and n8n; see [INTEGRATIONS.md](INTEGRATIONS.md).
Every subscription requires an active signing secret (`POST /v1/webhooks/secret`) and a public HTTPS `target_url` checked through `netguard` (private, loopback, link-local, metadata, HTTP, or credential-bearing URLs return `422`). Deliveries are signed with `X-VS-Signature` (`t=<unix>,v1=<hex>`) and include `X-VS-Delivery` and `X-VS-Event`. Another tenant's subscription always returns `404`.

### `GET /v1/integrations/connectors`

Lists supported automation connectors (`zapier`, `make`, `n8n`), their MIT license and action/trigger catalogs, supported events (`job.succeeded`, `job.failed`, `job.canceled`), signing header names, and live parity validation status against this server's templates and voices.

### `GET /v1/integrations/connectors/{connector}`

Exports the schema-validated connector package or app definition for `zapier`, `make`, or `n8n`, tailored to this server's templates and installed voices. Optional query `base_url` overrides the public HTTPS origin (`422` if not a valid HTTPS URL without query/fragment). Unknown connector returns `404`.

### `POST /v1/integrations/connectors/validate`

Validates all three connector descriptors (n8n, Make, Zapier) for structural integrity, HTTPS endpoints, unsubscribe placeholder syntax, and template/voice parity. Optional body `{"base_url": "https://..."}`. Returns `{valid, base_url, connectors, template_ids, voice_ids, events}`.

### `POST /v1/integrations/webhooks/verify`

Verifies an `X-VS-Signature` header and raw JSON webhook body against the authenticated tenant's active webhook signing secret. Body: `{"signature": "t=...,v1=...", "body": "...", "tolerance_s": 300}`. Returns `200 {valid: true, timestamp, delivery_id, event}`, `401` on invalid/expired signature, or `422` when the tenant has no signing secret. Never echoes the signing secret.

### `POST /v1/webhooks/subscriptions`

Registers a tenant-owned REST Hook subscription (`201`) for `connector` (`zapier`, `make`, or `n8n`), `target_url` (public HTTPS only; stored sanitized without query/fragment in responses), and `events` (non-empty list from `job.succeeded`, `job.failed`, `job.canceled`; `job.cancelled` normalizes to `job.canceled`; defaults to `["job.succeeded"]`). Requires a signing secret first (`422` without one).

### `GET /v1/webhooks/subscriptions`

Lists this tenant's active REST Hook subscriptions, oldest first. Optional query `connector` (`zapier`, `make`, `n8n`) filters by platform.

### `GET /v1/webhooks/subscriptions/{subscription_id}`

Inspects one owned active REST Hook subscription. Returns `404` when missing, unsubscribed, or owned by another tenant.

### `DELETE /v1/webhooks/subscriptions/{subscription_id}`

Unsubscribes and deactivates one owned REST Hook subscription. Returns `200 {"id": "...", "unsubscribed": true}`, or `404` when missing or owned by another tenant.

### `GET /v1/webhooks/subscriptions/{subscription_id}/deliveries`

Lists sanitized webhook delivery logs (`id`, `subscription_id`, `connector`, `delivery_id`, `event`, `status`, `status_code`, `error`, `target_url`, `created_at`) for one owned subscription. Returns `404` when missing or owned by another tenant.

### `POST /v1/webhooks/subscriptions/{subscription_id}/test`

Dispatches one signed synthetic test event (using the tenant's active signing secret and DNS-pinned HTTPS delivery) to an owned REST Hook subscription and records the delivery outcome. Returns `200` with the delivery record, or `404` when missing or owned by another tenant.

## The agent

Talk to the server in plain language; see [AGENT.md](AGENT.md). Off by default: until the operator turns it on, the two
POST routes answer 503 with the reason, store nothing and make no model call. Another tenant's conversation is 404.

### `GET /v1/agent/status`

`{"available": bool, "reason": string|null, "model": string, "tenant_month_usd": number}`. `tenant_month_usd` is this
tenant's Claude spend this calendar month (UTC), counting open and uncertain reservations. Video provider costs are not
included.

### `POST /v1/agent/conversations`

Body: `{"title": string?}` (at most 200 characters). 201 with `{id, title, granted_tools, created_at, updated_at}`.

### `GET /v1/agent/conversations`

This tenant's conversations, most recently active first. Query `limit` (1-100, default 50).

### `GET /v1/agent/conversations/{conversation_id}`

One conversation with `messages`: `{seq, role, content, created_at}`. `content` is a list of `text`, `tool_use` and
`tool_result` blocks.

### `POST /v1/agent/conversations/{conversation_id}/messages`

Body: `{"text": string}` (1-8000 characters). Waits for the answer and returns `{"run": <run>, "reply": string|null}`.
A model failure or a used-up budget is still a 200: read `run.status` and `run.stop_reason`. 409 if this conversation is
still answering another message.

### `GET /v1/agent/conversations/{conversation_id}/outcomes`

This conversation's videos checked against a brief, newest first, each with its `status`, `reason`, `revisions`,
`max_revisions`, `brief`, and `passes`: one `{job_id, score, passed, checks, at}` for each video checked. See
[Outcomes](AGENT.md#outcomes). Query: `limit` (1 to 100, default 50). 404 for another account's conversation.

### `POST /v1/agent/conversations/{conversation_id}/outcomes/{outcome_id}/cancel`

Starts no more checks or revisions, and answers the outcome. Doing it again changes nothing. A run already going keeps
going: use `.../interrupt` for that. Works while the agent is off. 404 for another account's outcome.

### `GET /v1/agent/conversations/{conversation_id}/runs`

What each message did, newest first; query `limit` (1-100, default 50). A run is `{id, conversation_id, status,
stop_reason, error, model, tool_calls, model_calls, input_tokens, output_tokens, cache_write_tokens, cache_read_tokens,
claude_usd, claude_unsettled_usd, started_at, finished_at}`. `claude_usd` is computed from provider-reported usage;
`claude_unsettled_usd` is what is still reserved because the charge is not known.

### `GET /v1/agent/conversations/{conversation_id}/actions`

Every tool call the model asked for, newest first; query `run_id` (optional) and `limit` (1-200, default 100). An action
is `{id, run_id, tool, outcome, status_code, arguments, created_at, finished_at}`. `outcome` is `started`, `ok`,
`refused`, `denied`, `invalid`, `unknown_tool` or `failed`. `arguments` keeps ids, numbers, true/false and known option
words; other text is `<text, N characters>`. See [AGENT.md](AGENT.md#audit-log).

### `PUT /v1/agent/conversations/{conversation_id}/grants`

Body: `{"tools": [string]}`, the whole list: anything left out is taken back. Allows the agent to use these destructive
tools in this conversation. 200 with the conversation. 422 for a name that is not a tool taking a grant. Works while the
agent is off. See [AGENT.md](AGENT.md#grants).

### `PUT /v1/agent/conversations/{conversation_id}/tool-modes`

Body: `{"modes": {tool: "auto" | "ask" | "check_first"}}`, the whole setting: a tool left out goes back to `auto`, and
earlier `check_first` yeses are cleared. 200 with the conversation (`tool_modes`, `approved_tools`). 422 for an unknown tool
or mode. 404 for another tenant's conversation. Works while the agent is off. See [AGENT.md](AGENT.md#permission-modes).

### `POST /v1/agent/conversations/{conversation_id}/runs/{run_id}/answer`

Body: `{"approve": boolean}`. Answers a run whose `status` is `waiting`, and whose `asks` list `[{id, name, input}]` the
tool calls. Waits for the run to go on, and returns the same `{run, reply}` as sending a message; the run can wait again.
409 if the run is not waiting or another request answered it. 404 for another tenant's run. 503 while the agent is off.
While a run waits, `POST .../messages` answers 409.

### `GET /v1/agent/conversations/{conversation_id}/events`

Query `after` (default 0), `limit` (default 200, up to 500). `[{seq, run_id, kind, data, created_at}]`, oldest first; `seq`
counts up with no gaps within a conversation. `kind`: `run_started`, `model_call_started`, `model_call_finished`,
`tool_started`, `tool_finished`, `assistant_text`, `waiting`, `answered`, `steer_received`, `steer_read`,
`interrupt_requested`, `run_finished` (`data`: `{status, stop_reason, reply}`). Works while the agent is off. 404 for another
tenant's conversation. `POST .../messages` and `POST .../answer` take `?wait=false`: 202 with `{run, reply: null}`, or 503
with `Retry-After` when too many run this way.

### `POST /v1/agent/conversations/{conversation_id}/runs/{run_id}/interrupt`

No body. Returns the run. Asking twice is the same as once. Works while the agent is off. 409 if the run has ended, 404 for
another tenant's run. The run ends with `status` `stopped`, `stop_reason` `interrupted`.

### `POST /v1/agent/conversations/{conversation_id}/runs/{run_id}/steer`

Body: `{"text": string}`, up to 8000 characters. Returns the run. 409 if it is waiting, has ended or is stopping; 429 with 5
unread; 404 for another tenant's run; 503 while the agent is off.

### `GET /v1/agent/costs`

This tenant's money for one calendar month (UTC). Works while the agent is off. Query `month` (`YYYY-MM`, default this
month); 422 for anything else.

`{month, model, price_version, tenant_cap_usd, claude, provider}`.

- `claude`: `{reconciled_usd, estimated_usd, charged_usd, reserved_for_reconciled_usd, model_calls, reconciled_calls,
  estimated_calls, uncertain_calls, refused_calls, input_tokens, output_tokens, cache_write_tokens, cache_read_tokens}`.
  `charged_usd` is `reconciled_usd` plus `estimated_usd`.
- `provider`: `{recorded_usd, jobs, jobs_with_a_record, agent_recorded_usd, agent_jobs, not_recorded}`. Only what jobs wrote
  down; `not_recorded` lists what is not counted. Not added to the Claude money. See
  [AGENT.md](AGENT.md#costs-and-traces).

### `GET /v1/agent/conversations/{conversation_id}/trace`

What each run did, newest run first. Works while the agent is off. Query `limit` (1-50 runs, default 20). 404 for another
tenant's conversation.

`[{run, events}]`, with `run` as in the runs list and `events` in the order they happened, each with `kind`, `at` and
`finished_at`:

- `model_call`: `state`, `model`, `price_version`, `provider_message_id`, `reserved_usd`, `charged_usd`, `estimated` (true
  when `charged_usd` is only the reservation), the four token counts and `note`.
- `tool_call`: `tool`, `outcome`, `status_code`, `arguments`, `result` (the text the model got, at most 2000 characters;
  untrusted data), and for a paid tool that started a job, `job_id`, `job_status` and `provider_usd`.

### `GET /v1/agent/memory`

This tenant's notes, oldest first: `[{id, text, source, run_id, created_at}]`. `source` is `user` or `agent`; `run_id` is
the run that wrote an agent's note. Works while the agent is off. See [AGENT.md](AGENT.md#memory).

### `POST /v1/agent/memory`

Body: `{"text": string}`, 1-300 characters; whitespace folds to one line. 201 with the note, or the note already kept with
the same text. 422 if it is blank, holds control characters or looks like a key or token (the text is not echoed). 409 at
the limit, `VS_AGENT_MEMORY_MAX_NOTES`. Works while the agent is off.

### `DELETE /v1/agent/memory/{note_id}`

200 with the deleted note. 404 if there is no such note on this tenant. The next run no longer sends it to the model. Works
while the agent is off.

### `GET /v1/agent/tools`

What the agent can do: `[{name, description, paid, needs_grant}]`.

### `POST /v1/agent/schedules`

Run a prompt at set times. Body: `{name, prompt, cron, time_zone, missed_policy?, granted_tools?, max_usd_per_run?,
max_paid_actions?}`. `missed_policy` is `skip` (default) or `run_once`. 201 with the schedule. 422 for a bad cron or time
zone, a cron that never runs or runs too often, or a tool a schedule cannot be given. 409 at the account's limit of
schedules. 503 while the agent is off. See [AGENT.md](AGENT.md#schedules).

### `GET /v1/agent/schedules`

### `GET /v1/agent/schedules/{schedule_id}`

`{id, name, prompt, cron, time_zone, missed_policy, status, pause_reason, granted_tools, max_usd_per_run, max_paid_actions,
next_run_at, consecutive_failures, created_at, updated_at}`. `status` is `active`, `paused` or `cancelled`. `limit` on the
list: 1 to 100, default 50.

### `POST /v1/agent/schedules/{schedule_id}/pause`

### `POST /v1/agent/schedules/{schedule_id}/resume`

### `POST /v1/agent/schedules/{schedule_id}/cancel`

200 with the schedule. 409 if it is cancelled, which is final. Pause and cancel work while the agent is off; resume answers
503 then. Resume runs from the next time after now, and clears `pause_reason` and the failure count.

A continuous schedule has `"mode": "continuous"`, `delay_seconds` and `max_runs`, and no `cron` or `time_zone`. The answer
also has `mode`, `delay_seconds`, `max_runs` and `runs_done`, and `status` can be `finished`, which `pause` and `resume`
answer with 409. See [AGENT.md](AGENT.md#continuous-mode).

### `GET /v1/agent/alerts`

### `POST /v1/agent/alerts/{alert_id}/read`

Schedules the server stopped, newest first: `id`, `schedule_id`, `schedule_name`, `reason`, `created_at`, `read_at`.
`?unread=true` leaves out those already read. Both work while the agent is off; another tenant's alert is 404. See
[AGENT.md](AGENT.md#alerts).

### `GET /v1/agent/schedules/{schedule_id}/occurrences`

Newest first: `[{id, scheduled_for, status, detail, conversation_id, run_id, started_at, finished_at}]`. `limit`: 1 to 200,
default 50.

## Studio: edit media by editing its words

### `PUT /v1/studio/projects/{project_id}/editing-workflow`

Create the recorded-video workflow with `{"brief":"...","expected_revision":0}`. Repeating the same brief
returns the existing workflow. To change it, provide the current `expected_revision`; old stages become stale.

### `GET /v1/studio/projects/{project_id}/editing-workflow`

Returns the brief, revision, the six stages and their states, hashes, checks, unverified items and preview links.
The stage order is `cut`, `beat_plan`, `look`, `motion`, `media_sound`, `qa`. A changed project transcript, cut,
brief or prior artifact invalidates dependent stages. Publication is never authorized by this workflow.

### `POST /v1/studio/projects/{project_id}/editing-workflow/stages`

Queue a typed stage using the current `expected_revision`; the response is a `studio_editing_stage` job (202).
Wait for it to finish, then read the workflow. An `Idempotency-Key` makes a retry return the same job. The cut and
motion stages name succeeded `studio_render` jobs of this project. Media/sound may instead name a render of a child
project produced by this project's `studio_cleanup` job, using `cleanup_job_id`; the cleaned source and render must
have matching SHA-256 evidence. QA uses that final render. Changed or deleted cleanup projects make both stages stale.
Current cut, transcript and output SHA-256 are checked. Beat plans name time ranges and source word IDs. Look creates
three caption-profile samples on fresh frames. After approval, render the motion sample and final output with
`editing_look_sha256` set to the look artifact hash. For a cleanup child, also set `editing_workflow_project_id` to the
original project. The renderer uses the frozen approved caption settings. QA measures loudness, black and frozen intervals and supplies three fresh frames. The
measurements do not establish visual review, listening, lip sync, full decode or audio/video stream alignment.

### `GET /v1/studio/audio-effects`

List music and sound-effect IDs from the configured effects pack, with duration, license and file-presence data.
Use `kind=music` or `kind=sfx` to filter. A listed file is hash-checked again when it is rendered.

### `POST /v1/studio/projects/{project_id}/editing-workflow/stages/{stage}/approve`

Review `look`, `motion`, or `qa` with `expected_revision` and the exact `artifact_sha256`. A changed artifact or
input is rejected with 409. QA approval also requires `visual_reviewed` and `audio_listened`, and refuses measured
problems. `lip_sync_reviewed` is a separate optional human attestation. The conversational agent must obtain a fresh
user answer for each artifact; a blanket tool grant does not approve one. Approval does not authorize publication.

### `GET /v1/studio/projects/{project_id}/editing-workflow/previews/{stage_hash}/{name}`

Returns an authenticated, tenant-scoped PNG generated for a look or QA artifact. The response is not publicly cached.
Each preview is content-hashed; an absent or changed preview returns 404.

The agent video-editing API. Full guide, job model and examples: [AGENT_API.md](AGENT_API.md). A *project* is a video or
audio file with a transcript and a cut. Everything that takes time is a job: queue it, then `GET /v1/jobs/{id}?wait_s=25`
until `status` is `succeeded`, `failed` or `cancelled`, then `GET /v1/jobs/{id}/files` for signed download links. Calls
that queue a job are rate-limited per API key (ten at once, then one every five seconds) and take an `Idempotency-Key`
header. All answers are tenant-scoped: another tenant's project is 404.

### `POST /v1/studio/media`

`multipart/form-data` with `file` (mp4, mov, mkv, webm, wav, mp3 or m4a; at most 512 MB, and the plan's upload limits
apply), and optional `name` and `folder`. Checks the file like an upload and answers `201` with the project. Larger files:
`POST /v1/uploads` in chunks, then `POST /v1/studio/projects`.

### `POST /v1/studio/media/import`

Body `{url, filename?, name?, folder?}`. Queues a job (`202`) that fetches a public https link, checks the file like an
upload and makes the project; the job's result has `project_id`. Links that resolve to private addresses are refused
with `422`; redirects are followed up to three times and each one is checked again.

### `POST /v1/studio/projects`

Body `{upload_id | job_id, name?, folder?}`: a project from a ready upload, or from a finished video job (a generated
video can then be edited like any other). `201` with the project.

### `GET /v1/studio/projects`

Newest first. Query: `folder`, `recursive`, `q` (words in the name or the transcript), `limit` (1 to 100), `before`.

### `GET /v1/studio/folders`

`[{folder, projects}]`. A folder is a path like `/interviews/2026`; it exists while a project is in it.

### `GET /v1/studio/projects/{project_id}`

`{id, name, folder, kind, status, duration_ms, edited_duration_ms, words, active_edits, upload_id, source_job_id,
tts_voice, created_at, updated_at}`. `status` is `needs_transcript` or `ready`; `kind` is `media` or `animated`.

### `GET /v1/studio/projects/{project_id}/markers`

Read the project's editorial point markers. The response contains a `revision` and a `markers` array.
Each marker has a caller-chosen UUID `id`, integer `source_ms` on the original master clock, and a plain-text
`label`. The list stays in source-time order, including after cuts. Markers at the same time keep the order
set by the caller. A ready master with a known positive duration is required. A transcript is optional.

### `PUT /v1/studio/projects/{project_id}/markers`

Replace the complete marker list with `{"expected_revision":"<revision from GET>","markers":[...]}`.
Use an empty array to clear it. Supply up to 256 distinct marker IDs, one printable label of 1–512 characters
per marker, and times from zero up to but excluding the master duration in milliseconds. Labels must contain
visible text. A successful response has the same shape as GET. Repeating a write that already matches the
stored list returns its current revision. A stale write that would change the list returns 409. Invalid
markers return 422. A missing or foreign project returns 404, and an unavailable master returns 409.
Changing markers preserves the cut, transcript and render freshness. On the playback clock, cuts omit
removed markers and repeated segments repeat their markers. Undo restores the markers in the restored range.

### `PATCH /v1/studio/projects/{project_id}`

Body `{name?, folder?}`.

### `DELETE /v1/studio/projects/{project_id}`

Removes the project, its transcript and its edit history. The upload or job video stays.

### `POST /v1/studio/projects/{project_id}/transcribe`

Body `{model?, language?, reference_text?}`. Queues a job (`202`) that listens with word timings using local speech recognition.
`model`: `tiny`, `base`, `small`, `medium` (with `.en` for English only). Run it again to redo the transcript: word numbers
change, so the cut is cleared.

Supply `reference_text` for a known narration script, up to 6,000 words and 50,000 characters. Matched words
use the script's spelling and punctuation with the timestamps measured from the audio. Words heard outside the
script keep their recognized text and timing. Reference words with no match are omitted. The completed job
reports the counts and `matched`, `partial`, or `unmatched` in `result.reference_alignment`. Use them to flag sections that need review.

### `GET /v1/studio/projects/{project_id}/transcript`

Query `format` = `json` (default: numbered words with times, and subtitle cues), `txt`, `srt` or `vtt`; `edited=true` for
the words of the current cut, retimed to its output. `409` before the first transcription.

### `POST /v1/studio/projects/{project_id}/edits`

Body `{ops: [...], label?}`. Operations name words by their number in the source transcript, so none shifts another:
`delete_words` / `keep_words` / `move_words` (`from_word`, `to_word`, `before_word`), `delete_range` / `keep_range`
(`start_ms`, `end_ms`), `remove_fillers` (`words?`), `remove_silences` (`min_silence_ms`, `keep_ms`), `reset`. Cuts land
in the middle of the silence on each side of a word. Answers `{edit, project}`; `edit.diff` lists the words removed,
restored or moved, with text and times, and the new length. Nothing is rendered. A bad operation is `422` naming the
operation and the reason, and changes nothing.
For `move_words`, `before_word` must still be present in the current cut. If omitted, the moved words play last.

### `GET /v1/studio/projects/{project_id}/edits`

The history, oldest first: `[{id, seq, label, actor, ops, diff, undone, created_at}]`. `actor` is `api` or `agent`.

### `POST /v1/studio/projects/{project_id}/edits/undo`

Takes back the latest edit still in force and puts back the cut it replaced. `409` when there is none.

### `POST /v1/studio/projects/{project_id}/instructions`

Body `{instruction, render?}`. Runs one turn of the editing agent (`/v1/agent/...`, same budget, permissions and history)
on the project. `{conversation_id, run_id, status, reply, edits, diff, jobs}`: the edits it made and their combined diff.
`503` while the agent is off.

### `POST /v1/studio/projects/{project_id}/render`

Body `{aspect: source|9:16, caption_style?, normalize, soundtrack?, broll?}`. B-roll placements name an uploaded
`asset_name`, `start_ms`, `end_ms` and `layout`. A workflow render requires each placement to fit a beat with a
graphic reason. The worker validates and hashes each tenant-owned clip, composes it below captions, and records the
clip and its supplied license. The exported desktop timelines do not include these placements.

A soundtrack can name a configured `music_id`,
`music_gain_db`, `duck`, and up to eight `cues` with `asset_id`, `start_ms`, and `gain_db`. It requires video with audio.
The job fails if an asset is missing or changed; its result records the asset hashes and licenses. Queues a job that renders the current cut. Files: `output.mp4`
(or `output.m4a` for audio), `captions.srt`, `transcript.{txt,srt,vtt,json}`, `edit.otio`, `edit.fcpxml`, `edit.edl`,
`cut.json`. The result has `duration_ms`, `width`, `height`, `cuts`, `removed_ms`.

### `POST /v1/studio/projects/{project_id}/compositions`

Creates an editable cut from an ordered list of verified source videos in this project. The request requires local media storage.

```json
{"name":"Interview cut","graph":{"width":1080,"height":1920,"clips":[{"asset_id":"00000000-0000-4000-8000-000000000001"}]}}
```

HTTP 202 returns `job_id` and the new output `project_id`. Poll `GET /v1/jobs/{job_id}` until success to open the output project.
Repeating the same request with the same `Idempotency-Key` returns its receipt. A changed request with that key returns 409.
A missing source or project returns 404. A quota denial returns 429 with `Retry-After`. The worker checks the encoded master's
actual size against storage limits before it publishes the cut.

### `POST /v1/studio/projects/{project_id}/clips`

Body `{count: 1-10, min_seconds, max_seconds, caption_style}`. Queues a job that picks the strongest 9:16 highlights of
the current cut and renders each with captions: `clip-1.mp4` ... and `clips.json` (times, scores, reasons).

### `POST /v1/studio/projects/{project_id}/cleanup`

Body `{denoise, eq, target_lufs}`. Queues a job: denoise, equalise, level to the target. The result's `project_id` is a
new project with the same words and cut; `loudness_before` and `loudness_after` are measured.

### `POST /v1/studio/projects/{project_id}/revoice`

Body `{from_word, to_word, text, voice?, speed?}`. Queues a job that says the phrase again in a text-to-speech voice and
splices it in. The voice is `voice`, else the project's own (a video made by this server). New project; the result has
`delta_ms`. A picture that has to last longer or shorter is held on its last frame or cut short: lips will not match.

### `GET /v1/studio/projects/{project_id}/timeline`

Query `format` = `otio`, `fcpxml` or `edl`. The current cut as a timeline for a desktop editor, with captions as markers.

### `POST /v1/studio/animations`

Body `{topic, format, aspect, name?, folder?}`. Queues a job that makes a whole animated video; the result's `project_id`
is a new project, already transcribed. `503` unless the operator set `VS_STUDIO_ANIMATION`.

### `GET /v1/studio/usage`

Query `days` (1 to 366). `{totals: {kind: {unit, quantity}}, daily}`; kinds `media_minutes`, `renders`, `images`,
`animated_minutes`, `tts_chars`. Kept for billing.

### `GET /v1/studio/capabilities`

What the server offers: speech models, edit operations, caption styles, timeline and transcript formats, clip limit, and
whether animation is ready.

### `GET /v1/studio/projects/{project_id}/sources/{asset_id}`

Returns metadata for the selected original media file in an accessible project. The asset must belong to that project's source inventory.

### `POST /v1/studio/projects/{project_id}/private-publications`

Pins a finished, owned render and its captions as a private Studio share. Repeating this operation on a shared page immediately makes the selected current render private and withdraws anonymous media tickets.

### `GET /v1/studio/shared/{slug}`

Returns the title, duration, media type, visibility and signed playback URL for an active public or unlisted cut. Private, deleted and unknown pages return 404. The playback URL supports byte ranges and `?captions=true` for the edited WebVTT. Replacing the active render, changing the page to private or deleting its source project prevents further anonymous reads.

## Descript-compatible editing API

Use the same workspace bearer key as the native Studio API. The [client guide](AGENT_API.md#descript-compatible-clients) includes example requests and supported options.

### `GET /v1/descript/status`

Returns the workspace ID, workspace name and compatibility API version for the authenticated key.

### `GET /v1/descript/projects`

Lists accessible projects. Filter by name, direct folder or creation and update timestamps. Pass the returned cursor with the same filters and sort order to read another page.

### `GET /v1/descript/projects/{project_id}`

Returns project metadata, source file inventory and available compositions. Single-composition projects use their project UUID as their composition ID.

### `GET /v1/descript/search`

Finds project names, phrases in the current edited transcript, filenames and folder names. A `project_folder` result opens the folder's direct projects and child folders. The name filter matches the final path component. The date filter uses changes to direct project membership or to the set of visible child folders. For paths that existed before folder tracking began, the initial timestamp records when Studio registered them. Folders appear while they contain a live project at any depth. Reusing a path in the same workspace restores its folder ID.

A library file links to its original in the signed-in workspace. A `media_library_folder` result opens the media folder and supplies its ID for further drive imports. Its date reflects changes to the folder, its direct child folders and its file membership. Project media links open the containing project with the matching source selected.

### `GET /v1/studio/project-folders/{folder_id}`

Returns the workspace folder's name, full path and a page of direct members. Folders precede projects. Within each group the order is by path or name, then UUID. The default page has 50 members. Set `limit` from 1 to 100 and pass `next_cursor` as `cursor` for the next page. An empty, missing or foreign folder returns 404.

### `GET /v1/studio/drive-media/folders/{folder_id}`

Returns the owned folder path, immediate child folders and ready files. Removed files disappear from the folder. Empty folders remain available for later imports.

### `POST /v1/descript/jobs/import/project_media`

Creates a private project from one named audio or video file. Supply an HTTPS source or request a signed upload with its content type and byte length. HTTP 201 returns the project and job IDs. For direct uploads, send the bytes to the returned URL before it expires. Poll the job to retrieve verified media duration and completed transcription.

To add originals to an existing project, supply its `project_id` and 1–100 plain filenames in `add_media`, each with
an HTTPS URL and optional transcription language. The project must have a ready uploaded master in the local store.
HTTP 201 identifies the same project immediately. Project creation options apply only to new projects.
HTTP 400 identifies a filename already in the project or reserved by another running or queued import.
After deleting an original, a new import can reuse its filename. The replacement receives a new asset ID.

An existing-project import accepts WAV, MP3, M4A, native FLAC and the supported video containers. Its total source limits
are 150 MiB and four minutes, subject to workspace upload and storage quotas. Studio verifies and transcribes the
batch before it adds the originals together. A cancelled or failed batch adds no files or media charges. Input
durations appear in the public job result. The authenticated native job result includes `source_asset_ids` and
word-timed `source_transcripts` keyed by filename. The existing master, timeline and edited transcript remain
available throughout the import. Direct uploads and composition creation require a new project.

With local media storage, `add_compositions` accepts one flat composition and up to 100 named videos. Use public HTTPS sources, or mix one signed PUT video with one or more HTTPS videos. A mixed request returns one job and an upload URL for the named PUT source. Upload its declared bytes as `application/octet-stream` before polling for the composition result.
Each clip references a plain filename from `add_media`. Files omitted from the timeline remain in the project. The clip array
sets playback order and can repeat a source. The composition uses 30 fps and optional even canvas dimensions
from 16 to 4096 pixels. A muted clip silences the whole script layer. A source with video only contributes silence during its clips.
If no selected clip has an audio track, the timeline has an empty transcript. All sources together must fit within 150 MiB. The timeline accepts
up to 64 full-source clips and four minutes within the workspace plan. All sources can specify the same
transcription language, or all can omit it. Studio transcribes the assembled timeline locally and retains
the originals for project search and retrieval. The job result names the created composition and reports each
original's duration. Media usage counts each source once. A failed composition publishes no files.


### `GET /v1/descript/jobs`

Lists recent workspace jobs with optional type, project and UTC time filters. Continue with the returned cursor. The default lookback is seven days and the maximum is 30 days.

### `GET /v1/descript/jobs/{job_id}`

Returns a single job with its state, timing and type-specific result. Completed editing jobs report whether the composition changed. Successful publication jobs include the share and expiring file links.

### `DELETE /v1/descript/jobs/{job_id}`

Cancels queued work or requests a stop at the next worker checkpoint. A repeated cancellation returns HTTP 204. Completed and failed jobs return HTTP 409.

### `POST /v1/descript/export/transcript`

Exports the selected composition's transcript with the edit timing applied. Choose text, Markdown, HTML, RTF, DOCX or SRT. The response carries the document bytes and composition ID.

Set `include_markers` to include the labels from the project's editorial markers. Set `timecodes.on_markers` to include their times. Either option can be used alone. A cut hides markers in removed footage. Moving or repeating a source segment moves or repeats its markers in the export. Undo restores markers with their footage. The configured offset applies to the displayed times.

Documents place a marker on its own line between words and retain its exact time when it falls inside a word. In SRT, Studio displays the marker at its edited time for up to two seconds, ending at the next marker or the end of the composition. Markers at the same time share a cue. While a marker is visible, spoken captions remain visible on separate lines. The source transcript stays available through the native Studio transcript endpoint.

### `GET /v1/descript/agent/models`

Lists models and aliases a workspace can request. An unavailable editing agent returns an empty catalog. An installed, tool-capable local Ollama model can record token usage with zero external model fees.

### `POST /v1/descript/jobs/agent`

Queues a prompt against a private project. A successful submission returns HTTP 201 with a project URL, job ID, conversation ID and model selection. Poll the job to retrieve the response and the effect on the composition.

Use exactly one of `project_id` and `project_name`. With `project_name`, the local media store supports a private, silent 720 × 1280 title card lasting 1–10 whole seconds. For example, send `Create a 3-second title card that says "Welcome home".` for exact text or `Create a 3-second title card about "spring hiking".` for a model-written headline. Ordinary card requests also work, such as `I need a 4 second opening card reading “Pocket File Lab”.` Give one opening, closing or title card, one integer duration, and one quoted line or topic. The displayed line uses 1–60 printable ASCII characters. The title is part of the video image. Omit `team_access` or set it to `none`. New projects start their own composition and conversation. The request reserves the project ID. Job success confirms its verified H.264 master is ready for time-range edits, renders and private publication. A failed or cancelled creation can leave the reserved project without media. Other creation prompts return HTTP 400. Model calls use the configured agent budget. A successful creation uses one render and its actual duration.

### `POST /v1/descript/edit_in_descript/schema`

Creates a single-use partner link for one approved HTTPS media source. The recipient signs in and confirms the import into their workspace. The link expires after three hours.

### `POST /v1/descript/jobs/publish`

Queues an immutable render of the selected project composition. Choose video or audio and poll the returned job. For video, 1440p and 4K select a 1440- or 2160-pixel short side, up to 3840 pixels on the long side. Omitting `access_level` makes the share private. Explicit public and unlisted links support anonymous playback and byte ranges. Unlisted pages request no indexing. A later publication updates the stable page for that composition and media type.

### `GET /v1/descript/published_projects/{publishedProjectSlug}`

Retrieves publication metadata for an accessible share. Its subtitles and duration belong to the active render. Updating the project's transcript takes effect on the next publication.

## For agents: llms.txt and MCP

### `GET /llms.txt`

Public, plain text: what an agent needs to use this API ([llmstxt.org](https://llmstxt.org) layout). The dashboard's
domain serves the same text at `/llms.txt`.

**MCP server.** `video-studio-mcp` is a [Model Context Protocol](https://modelcontextprotocol.io) server over stdio. It
runs on your machine and calls this API with your API key, so quotas and tenant isolation are the same as for any API
call. Tools: `create_job`, `job_status`, `job_files`, `list_templates`, `list_voices`, and the studio tools listed in
[AGENT_API.md](AGENT_API.md#mcp-server).

```bash
uv tool install 'video-studio[mcp] @ <path to this repository>'
```

```json
{"mcpServers": {"video-studio": {
  "command": "video-studio-mcp",
  "env": {"VS_API_URL": "https://<your server>", "VS_API_KEY": "<api-key>"}
}}}
```

Without the two variables it uses the login saved by `video-studio login`, and exits with a message if there is none.

## Voicebox: bring your own voices

A tenant can connect their own [Voicebox](https://github.com/jamiepine/voicebox) server and narrate jobs with its
voice profiles (preset, cloned or designed voices). Video Studio never hosts Voicebox: each tenant runs theirs and
gives its https URL. Setup guide: [VOICEBOX.md](VOICEBOX.md).

Network rules (the worker fetches this URL, and it shares a network with the database): `https` only; the host
must resolve to public addresses only, checked when the URL is saved and again on every request (the connection
goes to the address that was checked, so DNS rebinding cannot reach an internal host); at most 3 redirects, each
checked the same way, and the token is sent only to the saved host; connect timeout `VS_VOICEBOX_CONNECT_TIMEOUT_S`
(5 s), read timeout `VS_VOICEBOX_READ_TIMEOUT_S` (30 s), 2 MB cap on JSON and 50 MB on audio. A Voicebox on a
laptop must be exposed through an https tunnel (for example `cloudflared tunnel --url http://localhost:17493`).

### `GET /v1/integrations/voicebox`

The tenant's saved connection: `{"base_url": str, "has_token": bool, "created_at", "updated_at"}`. The token is
never returned. Responses: `200`; `401` — bad key; `404` — no connection.

```bash
curl -s -H "Authorization: Bearer $KEY" "$BASE/v1/integrations/voicebox"
```

### `PUT /v1/integrations/voicebox`

Save (or change) the connection. Body: `{"base_url": str, "token": str | null}`. `base_url` is normalised (lower-case
host, no trailing slash) and must be `https`, with no user info, query or fragment. `token` is an optional bearer
token for a Voicebox behind an authenticating proxy: omit it to keep the stored token, send `null` or `""` to remove
it. The token is encrypted at rest (AES-GCM, key derived from `VS_SIGNING_SECRET`; rotating that secret means
entering the token again). The URL is not called here; use the test endpoint.

Responses: `200` — the saved connection (as `GET`); `401`; `422` — not https, a private or internal address, or a
malformed URL (the message says which); `503` — `VS_SIGNING_SECRET` is not set, so a token cannot be stored.

```bash
curl -s -X PUT -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"base_url": "https://my-voicebox.example.com", "token": "optional"}' "$BASE/v1/integrations/voicebox"
```

### `DELETE /v1/integrations/voicebox`

Remove the connection. Jobs already queued with a Voicebox voice then fail with a clear error (they never switch
to another voice). Responses: `204`; `401`; `404` — no connection.

### `POST /v1/integrations/voicebox/test`

Call the saved Voicebox's `/health` and list its profiles. `200` whenever a connection exists:
`{"ok": true, "host", "status", "model_loaded", "gpu_type", "version", "profiles": int}` or
`{"ok": false, "host", "error": str, "retryable": bool}` (the error names the host, never the token).
Responses: `200`; `401`; `404` — no connection.

```bash
curl -s -X POST -H "Authorization: Bearer $KEY" "$BASE/v1/integrations/voicebox/test"
```

### `GET /v1/caption-styles`

Named caption styles, for generated videos (`caption_style` in `POST /v1/jobs`) and uploads (`captions.style`).
Same shape as `GET /v1/templates` (`id`, `name`, `description`, `caption_style`) plus:

| Field | Meaning |
|---|---|
| `animation` | `pop`, `bounce` (words appear one by one), `highlight` (the spoken word changes colour), `sweep` (colour fills each word as it is spoken), `boxed` (a box marks the spoken word), `underline` (a bar slides under the spoken word), `fade` (words fade in as spoken), `emoji`, `static` |
| `accent_color` | Colour of the spoken word, underline or key words |
| `font` | The default font; a `caption_font` replaces it |
| `uppercase`, `words_per_page` | Text case and how many words show at once |
| `position` | `upper`, `middle` or `lower`. Every style stays inside the 9:16 safe zone: below the top 10% and above the bottom 20% of the frame, which platform headers and buttons cover |
| `box` | A rounded box is drawn behind the text |
| `emoji` | Icons above key words by default (`caption_emoji` overrides) |
| `active_word` | The style marks the word being spoken, using word timings |
| `preview_url` | `GET /v1/caption-styles/{id}/preview.png` |

Styles: `pop`, `highlight`, `sweep`, `emoji`, `boxed`, `classic`, `neon`, `typewriter`, `underline`, `minimal`,
`headline`, `bounce`, `fire`, `soft-fade`. The first five keep their earlier look.

Responses: `200`; `401` — bad key.

```bash
curl -s -H "Authorization: Bearer $KEY" "$BASE/v1/caption-styles"
```

### `GET /v1/caption-styles/{style_id}/preview.png`

A 360×640 PNG of the style on a plain gradient, third word just spoken. Public (no key): it holds no tenant data,
so a page can use it as an `<img>` source. Cached for a day. `404` for an unknown style.

```bash
curl -s -o neon.png "$BASE/v1/caption-styles/neon/preview.png"
```

### `POST /v1/caption-fonts`

Upload a TTF or OTF font for this tenant's captions. The request body is the raw font file
(`Content-Type: application/octet-stream`); the rest are query parameters:

| Parameter | Required | Meaning |
|---|---|---|
| `filename` | yes | 5–200 characters, must end in `.ttf` or `.otf` |
| `license_attestation` | yes | 10–1000 characters: your statement that you may use this font in videos (for example `SIL Open Font License 1.1`). Stored with the font and returned by every font endpoint |
| `name` | no | Display name (≤ 100 characters); default: the font's family and style |

The font must start with a TrueType/OpenType signature (WOFF, WOFF2 and `.ttc` collections are refused) and must
load and draw letters; this check runs in a separate process with a 15 s limit. The file is stored under a name
built from UUIDs only. Limits: `VS_CAPTION_FONT_MAX_BYTES` (default 5 MiB) per file and
`VS_CAPTION_FONTS_PER_TENANT` (default 20) per tenant.

Responses: `201` — `CaptionFont` (`id`, `name`, `filename`, `format`, `family`, `size_bytes`, `sha256`,
`license_attestation`, `created_at`); `401`; `409` — the tenant already has the maximum number of fonts; `413` —
file too large; `422` — wrong extension, not a font, a font that does not load, or a missing/short attestation.

```bash
curl -s -X POST "$BASE/v1/caption-fonts?filename=Inter-Bold.ttf&license_attestation=SIL%20OFL%201.1" \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/octet-stream" --data-binary @Inter-Bold.ttf
```

### `GET /v1/caption-fonts`

This tenant's fonts, newest first. Another tenant's fonts never appear.

### `GET /v1/caption-fonts/{font_id}`

One font. `404` when it does not exist or belongs to another tenant.

### `DELETE /v1/caption-fonts/{font_id}`

Delete the font file and record. Finished videos keep their look (each job holds its own copy); a queued job
that has not started rendering falls back to the default font. `404` when it does not exist or belongs to
another tenant.

## B-roll library

Clips a tenant uploads are matched to the narration (by tags) and used before any stock footage when a captioned
upload asks for B-roll. A clip is used in place; its `license` and `author` go into the video's credits. Every
route is per tenant: another tenant's clips never appear and cannot be deleted.

### `POST /v1/assets`

Query: `filename`, `tags`, `license`, `author`. Raw video bytes as the body. `filename` must end in `.mp4`, `.mov`, `.webm` or `.mkv`; it is lower-cased and
reduced to `a-z0-9-`, and its words are tags too. `tags` is comma-separated. Limits: `VS_ASSET_MAX_BYTES`
(default 500 MiB, else `413`) and `VS_ASSETS_PER_TENANT` (default 200). Responses: `201` `AssetOut`
(`name`, `size_bytes`, `tags`, `license`, `author`); `409` when the name exists or the limit is reached;
`422` for a bad name, wrong ending or empty body.

### `GET /v1/assets`

This tenant's clips, sorted by name.

### `DELETE /v1/assets/{name}`

Deletes the clip and its tags. `404` when it does not exist or belongs to another tenant.

The MCP server exposes `list_assets`, `upload_asset` and `delete_asset`.

## Channel profiles

A channel profile describes one YouTube channel a tenant runs: audience, niche, language, tone, series,
production defaults, research sources, restrictions, calls to action, disclosures, timezone, cadence and spend
limits (full field list in [CHANNELS.md](CHANNELS.md)). Profiles are versioned: an edit that changes `config`
writes a new `version`, and every job made for a profile keeps the version it was made from.

`ChannelOut`: `id`, `slug`, `name`, `version`, `youtube_channel_id` (`UC` + 22 characters, or null),
`credential` (`{"connected": bool, "bound_at"?}`; the credential itself is never returned), `config`,
`created_at`, `updated_at`. Every route is `404` for another tenant's profile.

### `POST /v1/channels`

Body: `slug` (`[a-z0-9-]`, 2–48, unique per tenant, else `409`), `name`, optional `youtube_channel_id`, optional
`config` (`ChannelConfig`; unknown keys are `422`). Responses: `201` `ChannelOut` (version 1); `409`; `422`.

```bash
curl -s -X POST "$BASE/v1/channels" -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"slug":"operator-daily","name":"OPERATOR DAILY","config":{"voice":"am_adam","timezone":"America/Denver"}}'
```

### `GET /v1/channels`

This tenant's profiles, sorted by `slug`. Responses: `200` list of `ChannelOut`.

### `GET /v1/channels/{profile_id}`

Responses: `200` `ChannelOut` with the current `config`; `404`.

### `GET /v1/channels/{profile_id}/versions/{version}`

An older config, exactly as the jobs made from it saw it. Responses: `200` `{version, config, created_at}`; `404`.

### `PATCH /v1/channels/{profile_id}`

Body (all optional): `name`; `config` (the whole `ChannelConfig`, replacing the current one; a changed config is
version N+1, an identical one keeps N); `youtube_channel_id` (`null` clears it). Changing `youtube_channel_id`
disconnects the credential, because it was verified for the old channel. Responses: `200` `ChannelOut`; `404`;
`422`.

### `PUT /v1/channels/{profile_id}/credential`

Connect a YouTube OAuth credential (the authorized-user JSON that `video-studio youtube login` writes:
`client_id`, `client_secret`, `refresh_token`; `token_uri` may only be Google's). The server asks YouTube which
channel the credential acts for (`channels.list mine=true`, needs the `youtube.readonly` scope) and stores it,
sealed with the tenant's key, only when that is the profile's `youtube_channel_id`. Responses: `200`
`ChannelOut`; `422` no `youtube_channel_id` yet, missing fields, or a credential for another channel; `502`
YouTube refused the lookup (a fixed message; the reason goes to the server log only); `503` the server cannot seal secrets (`VS_SIGNING_SECRET` unset).

### `DELETE /v1/channels/{profile_id}/credential`

Forget the credential. Responses: `204`; `404`.

### `GET /v1/channels/presets`

List built-in starter channel presets (`default`, `podcastclippings`, `spiritrising`) with their paused `ChannelConfig` defaults (`niche`, `audience`, `tone`, `template`, `caption_style`, `speed`, `format`, `duration_s`) and advisory legacy `production_defaults`. Presets are never bound to any external YouTube channel or schedule. Responses: `200` list of preset summaries.

### `POST /v1/channels/presets/{preset_key}/import`

Import one built-in starter channel preset into the authenticated tenant as a paused, unbound `ChannelProfile` (`youtube_channel_id: null`, empty cadence), optionally creating and linking a matching tenant brand kit (with no bundled logo; upload your own via `PUT /v1/brand-kits/{kit_id}/logo`). Optional body: `slug`, `name`. Responses: `201` `ChannelOut`; `404` unknown preset key; `409` duplicate channel slug.

## Commissioning

Commissioning turns channel evidence into concept commissions that a person reviews before any production starts.
A run takes a channel profile and an evidence source and proposes up to five concepts, each backed by at least two
evidence items. Each review decision is bound to one revision and its `content_hash`, so a stale or edited revision
cannot be approved. Approval materializes a production brief with `publication_authorized: false`. Commissioning
never publishes. Publication stays with `/v1/publications`, which approves a rendered artifact separately.

Slice 1 accepts two synthetic fixtures only. Every evidence item has `classification: "synthetic"` and a `source`
that starts with `SYNTHETIC FIXTURE (not real channel data)`, so the output cannot be read as channel analytics.
Dispatch reaches a dry-run producer only. It validates the brief and writes a receipt, and it creates no Job, Draft
or Publication.

Run object: `run_id`, `channel_profile_id`, `profile_version`, `profile_content_hash`, `snapshot_id`,
`source_kind` (`synthetic_fixture`), `fixture_id`, `synthetic` (true), `planner_mode` (`deterministic`),
`requested_count`, `produced_count`, `shortfall` (null, or `shortfall_count`, `minimum_support_per_concept`,
`reason`, and `unsupported_candidates`, each `{topic_key, supporting_items, reason}`), and `commissions`.

Commission object: `commission_id`, `run_id`, `channel_profile_id`, `profile_version` (the pinned profile version),
`topic_key`, `status` (`draft`, `ready_for_review`, `approved`, `rejected`, `deferred` or `dispatched`),
`current_revision`, `revision` (the current revision: `revision`, `status`, `content_hash`, `payload`,
`created_at`), `created_at`, `updated_at`. The single-commission route adds `revisions`, `decisions` and `brief`.
Revision status: `draft`, `ready_for_review`, `approved`, `rejected`, `deferred` or `superseded`.

Errors: `404` for an unknown id or another tenant's commission, run channel, or receipt; `409` for a stale revision,
a hash mismatch, a wrong status, an Idempotency-Key used for a different request, or no approved brief; `422` for an
invalid body, an unavailable producer, or a brief the producer rejects.

### `POST /v1/commissioning/runs`

Body: `channel_profile_id` (required), `fixture_id` (`synthetic-sufficient` or `synthetic-insufficient`), and
`requested_count` (1 to 5, default 5). Responses: `201` run object; `404` no such channel for this tenant; `422`.

```bash
curl -s -X POST "$BASE/v1/commissioning/runs" -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"channel_profile_id":"<profile id>","fixture_id":"synthetic-sufficient","requested_count":5}'
```

With `synthetic-insufficient` and `requested_count` 5, the run produces 2 concepts and reports a `shortfall` of 3.
It never fills the gap with unsupported topics.

### `GET /v1/commissioning/commissions`

This tenant's commissions, oldest first. Query: `run_id` and `status` (both optional). Responses: `200` list of
commission objects.

### `GET /v1/commissioning/commissions/{commission_id}`

Responses: `200` commission with `revisions` (in order), `decisions`, and the current `brief` (or null); `404`.

### `POST /v1/commissioning/commissions/{commission_id}/decisions`

Body: `decision` (`approve`, `revise`, `reject` or `defer`), `revision` (the revision you reviewed), `content_hash`
(that revision's 64-character hash), `notes` (optional, at most 2000 characters), and `changes` (required and
non-empty only for `revise`). `changes` may set `title`, `hook`, `angle`, `outline` (list), `visual_plan` (list),
`production_mode` (`filmfusion` or `animation`) and `target_length_seconds` (60 to 3600). Any other key is `422`.

The revision must be the commission's current one, the hash must match it, and it must be `ready_for_review` or
`deferred`. Repeating the identical decision returns `200` with `idempotent: true` and the same `decision_id`. A
different decision on a decided revision is `409`.

- `approve` materializes the brief and sets the commission to `approved`.
- `revise` supersedes the revision and creates revision N+1 as a `draft`. The response includes `new_revision`.
  Evidence citations carry over unchanged.
- `reject` is final: the commission becomes `rejected`, and no later decision or brief is accepted.
- `defer` parks the commission as `deferred`. A deferred revision is not final: it can later be `approve`d,
  `reject`ed, or `revise`d (which opens revision N+1 as a `draft`).

Responses: `201` recorded; `200` identical replay; `404`; `409`; `422`.

```bash
curl -s -X POST "$BASE/v1/commissioning/commissions/$CID/decisions" -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -d "{\"decision\":\"approve\",\"revision\":1,\"content_hash\":\"$HASH\"}"
```

### `POST /v1/commissioning/commissions/{commission_id}/revisions/{revision}/submit`

Moves the current `draft` revision to `ready_for_review`. Responses: `200` the revision; `409` it is not the current
revision or not a draft; `404`.

### `GET /v1/commissioning/commissions/{commission_id}/brief`

The brief of the current revision: `brief_id`, `commission_id`, `revision`, `revision_hash`, `decision_id`,
`brief_hash`, `payload`, `created_at`. The payload carries `publication_authorized: false`, `approved_revision`,
`approved_revision_hash`, `approval_decision_id`, the approved content, `evidence_ids` and `evidence_citations`.
Responses: `200`; `409` when the commission is neither `approved` nor `dispatched`; `404`.

### `POST /v1/commissioning/commissions/{commission_id}/dispatch`

Header: `Idempotency-Key` (required, 1 to 128 characters). Body: `producer` (`dry_run` is the only producer this
release runs; `filmfusion_draft`, `filmfusion_job` and `animation_studio` are reserved and answer `422`) and
`brief_hash` (must equal the current brief's hash).

Only an `approved` commission can be dispatched. A replay with the same key, commission, producer and brief returns
`200` with `replayed: true` and the same `receipt_id`. Reusing a key for any other request is `409`. A brief the
producer rejects is `422` and records a failed attempt, so that key cannot succeed later; retry with a new key.
Dispatch moves the commission to `dispatched`, and a second dispatch of it is `409`.

Receipt: `receipt_id`, `commission_id`, `brief_id`, `brief_hash`, `approved_revision`, `approved_revision_hash`,
`approval_decision_id`, `producer`, `status` (`dry_run_validated`), `dry_run` (true), `downstream_job_id` (null),
`publication_invoked` (false), `created_at`, and `replayed` on the dispatch response. Responses: `201` created; `200`
replay; `404`; `409`; `422`.

### `GET /v1/commissioning/receipts/{receipt_id}`

Responses: `200` the receipt; `404`.

## Presets and brand kits

A **preset** saves production settings (template, voice, speed, visuals, transition, effects, caption look). A
**brand kit** saves a client's look (caption style, font, emoji, `colors` `{primary, accent}` as hex, `logo_url`
as `https://...`). Pass an id as `preset_id` or `brand_kit_id` in `POST /v1/jobs`. Precedence, highest first: the
request, the preset, the brand kit, the channel profile. Colours and the logo address are stored and returned;
the caption renderer does not read them yet.

`PresetOut`: `id`, `kind` (`preset` or `brand_kit`), `name`, `config`, `created_at`, `updated_at`. Names are
unique per tenant and kind. Every route is `404` for another tenant's row.

### `POST /v1/presets`

Body: `kind`, `name` (1–100), `config` (checked against the kind; unknown keys, bad colours and unknown caption
styles are `422`). Responses: `201` `PresetOut`; `409` name taken; `422`.

```bash
curl -s -X POST "$BASE/v1/presets" -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"kind":"preset","name":"Daily","config":{"voice":"am_adam","caption_style":"pop"}}'
```

### `GET /v1/presets`

This tenant's rows, newest first. Query: `kind` (`preset` or `brand_kit`) filters. Responses: `200` list of
`PresetOut`.

### `GET /v1/presets/{preset_id}`

Responses: `200` `PresetOut`; `404`.

### `PATCH /v1/presets/{preset_id}`

Body (all optional): `name`; `config`, the whole config, which replaces the stored one. Responses: `200`
`PresetOut`; `404`; `409`; `422`.

### `DELETE /v1/presets/{preset_id}`

Jobs made from it keep the values they copied. Responses: `200` the deleted `PresetOut`; `404`.

### `POST /v1/jobs/{job_id}/preset`

Save a tenant-owned topic video job's creative settings (`template`, `caption_style`, `caption_font`, `caption_emoji`, `voice`, `speed`, `visuals`, `transition`, `effects`, `music`) as a named preset (`kind: "preset"`), enriching from on-disk `timeline.json` and `narration.json` when rendered.

Body (`JobPresetSave`): `name` (1–100, unique per tenant for presets), optional `overrides` (`PresetConfig` fields overriding extracted job values).

Responses: `201` `PresetOut`; `404` job or referenced custom template not found (including another tenant's); `409` preset name already exists; `422` non-video/upload job or invalid overrides.

## Quality scorecard (VS-15-007)

`scorecard.json` for each finished job (`video_studio/scorecard.py`, `video_studio/scorecard_api.py`). CLI:
`video-studio scorecard`. Tenant-scoped: another tenant's job is `404`.

### `GET /v1/jobs/{job_id}/scorecard`

Returns the saved scorecard with `publish_gate` (`open`, `reason`). `404` until one is made.

### `POST /v1/jobs/{job_id}/scorecard`

Body: `{"reference_profile_id": "bold"}` (optional, default the job's template). Measures the succeeded job's
`output.mp4` against that tenant's reference profile and saves it. `409` for a job that has not succeeded or whose
file is gone. Returns the scorecard.

### `POST /v1/jobs/{job_id}/scorecard/verdict`

Body: `{"verdict": "accepted" | "rejected" | "pending", "note": "..."}`. Records a person's verdict on the current
scorecard. `rejected` closes the publish gate. `409` with no scorecard.

A scorecard has `status` (`pass` or `needs_review`), `output_sha256`, `reference`, `bar` (the derived pace band and
the director thresholds), `measured`, `pacing` (each check with `measured`, `band`, `reference` and `passed`; `passed`
is `null` when the reference cannot give that check a band), `rubric`, `claims`, `final_qa`, `numeric`, `technical`,
`defects` (plain-language reasons) and `human_verdict`.

Publication approval (`POST /v1/publications/{id}/approve`) answers `409` while the gate is closed: no scorecard, a
scorecard for another file, `needs_review`, or a rejected verdict. The reason is in the response detail.

## Publications

A publication is the reviewed intent to put one finished job's `output.mp4` on one channel profile. Nothing here
uploads: the worker (`VS_PUBLISHING_ENABLED=true`) claims `approved` rows. CLI: `video-studio publications`. States and recovery rules:
[docs/PUBLICATIONS.md](PUBLICATIONS.md). All routes are tenant-scoped; another tenant's id is `404`.
`PublicationOut` has `id`, `channel_id`, `job_id`, `platform` (`youtube`, `tiktok`, `instagram`, `x` or `linkedin`), `state`, `metadata` (title, description, tags, privacy, kind,
disclosures, `destination_channel_id`, `channel_version`), `metadata_version`, `artifact_sha256`,
`approved_metadata_version`, `approved_at`, `publish_at` (UTC), `publish_at_local` (channel time zone),
`display_timezone`, `external_video_id` (YouTube video id, or the social post id: TikTok publish id, Instagram media id, X post id, LinkedIn post URN), `post_url` (set when a social post is live), `has_upload_session` (the session URI itself is never returned),
`attempts`, `next_attempt_at`, `last_error`, `last_error_kind`, `created_at`, `updated_at`.

### `POST /v1/publications`

Body: `{"job_id": uuid, "platform": "youtube"|"tiktok"|"instagram"|"x"|"linkedin" (default youtube), "channel_id": uuid?, "title"?, "description"?, "tags"?, "privacy": "private"|"unlisted"|"public" (default private), "publish_at": RFC 3339?, "next_slot": bool?}`.
A social platform needs its account connected to the channel first (see "Social platforms" below); TikTok takes `private` or `public`, while Instagram, X and LinkedIn take `public` only.
`channel_id` defaults to the job's channel. Title, description and tags default to the job's `metadata.json`, else
the topic; the channel's `description_notice` and synthetic-media setting are applied. `next_slot` schedules at the
channel's next cadence slot. Responses: `201` draft; `404` job or channel not found; `409` job not succeeded or
purged, `output.mp4` not on this server, job made for a different channel, or a live publication of this video
on this channel already exists (`detail.existing_id`); `422` no channel, `publish_at` in the past or not private,
`publish_at` with `next_slot`, or no cadence.

### `GET /v1/publications`

Newest first. Query: `channel_id`, `state`, `platform`, `limit` (1–500, default 100).

### `GET /v1/publications/{pub_id}`

One `PublicationOut`; `404` if it is not yours.

### `PATCH /v1/publications/{pub_id}`

Body: any of `title`, `description`, `tags`, `privacy`, `publish_at` (`null` clears it). A change bumps
`metadata_version` and drops the approval (state back to `awaiting_review`); an identical value changes nothing.
`409` once the video is uploading or on YouTube.

### `POST /v1/publications/{pub_id}/submit`

Draft → awaiting_review.

### `POST /v1/publications/{pub_id}/approve`

Body `{"metadata_version": int, "artifact_sha256": str}`: both must
match what is current, else `409`.

### `POST /v1/publications/{pub_id}/cancel`

Returns `{"publication": PublicationOut, "note": str}`; it is `409`
once YouTube holds the video (change or delete it in YouTube Studio).

### `POST /v1/publications/{pub_id}/reconcile`

Only for `reconciliation_required`. Asks YouTube about the saved upload session and never uploads
(`502` if YouTube does not answer).

### `POST /v1/publications/{pub_id}/resolve`

Only for `reconciliation_required`, after you checked the channel. Body: `{"video_id": str}` (found on the channel → `processing`) or
`{"confirmed_absent": true}` (→ `approved`, will upload again).

### `POST /v1/uploads`

Start a resumable upload of a source video (MP4, MOV, M4V, WebM or MKV with audio),
a voiceover (WAV, MP3, M4A or native FLAC), or a creative still image (PNG or JPEG).
The file extension selects the content checks. The response reports the selected upload kind.

Body: `{"filename": str (display only; never used as a path), "size_bytes": int > 0, "content_type": str?}`.

Returns `201` with an `UploadOut`: `id`, `kind` (`video` | `audio` | `image`), `sha256`, `filename`, `content_type`, `size_bytes`, `received_bytes`, `status`
(`pending` → `completing` while the content check runs → `ready` | `rejected`; `deleted` after `DELETE`, a job
purge or expiry), `error`, `duration_ms`, `width`,
`height`, `created_at`, `completed_at`, `chunk_size` (send chunks of at most this many bytes; 4 MiB),
`max_bytes` and `max_duration_s` (this plan's caps; for a voiceover `max_bytes` is at most 150 MB and
`max_duration_s` is the smaller of the upload cap and the plan's video length — free 60 s, pro 180 s, business
600 s — because the recording sets the video's length). `width` and `height` are `null` for a voiceover.

The completed upload exposes the SHA-256 of its original bytes. A still must contain one
image with at most 524,288 bytes, 2,048 pixels per side and four million pixels.
The reported dimensions include EXIF orientation. For stills, `duration_ms` is null
and `max_duration_s` is zero. Captioning jobs and Studio media projects require
time-based media. Creative workers can use the still's upload ID and digest as a picture
or an overlay layer.

Errors: `413` — larger than the plan's file cap (free 250 MB, pro 1 GB, business 3 GB), or the tenant's
unfinished and ready uploads together would exceed the plan's upload storage (free 1 GB, pro 10 GB,
business 30 GB; the reason says how much is used), or a voiceover over 150 MB; `415` — not a video or
voiceover file extension; `429` — five uploads
already in progress. Uploads expire automatically: unfinished ones 24 h after creation, ready ones 7 days after
their check unless a queued or running job uses them (status becomes `deleted`, `error` says why). Upload chunks draw from their own rate-limit bucket, so a large file does not use up the write
budget.

```bash
UPLOAD_ID=$(curl -s -X POST "$BASE/v1/uploads" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d "{\"filename\": \"talk.mp4\", \"size_bytes\": $(stat -f%z talk.mp4)}" | jq -r .id)
```

### `PATCH /v1/uploads/{upload_id}`

Append one chunk: the raw bytes as the body (any content type) and header `Upload-Offset` = the number of bytes
already received. Returns the `UploadOut` with the new `received_bytes`. A wrong offset answers `409` with the
expected offset in the `Upload-Offset` response header, so after a dropped connection a client reads
`received_bytes` (or that header) and continues from there. `413` — chunk larger than `chunk_size` or past the
declared size; `400` — empty body; `409` — upload no longer `pending`.

```bash
split -b 4194304 talk.mp4 part_ && offset=0
for f in part_*; do
  curl -s -X PATCH "$BASE/v1/uploads/$UPLOAD_ID" -H "Authorization: Bearer $KEY" \
       -H "Upload-Offset: $offset" --data-binary @"$f" >/dev/null
  offset=$((offset + $(stat -f%z "$f")))
done
```

### `GET /v1/uploads`

This tenant's uploads, newest first, without the deleted ones. Query `limit` (1-100, default 20).

### `GET /v1/uploads/{upload_id}`

The `UploadOut` (use `received_bytes` to resume). `404` for other tenants' uploads.

### `POST /v1/uploads/{upload_id}/complete`

Check the fully received file and make it usable. The check runs before anything decodes the video: magic bytes
must be MP4/MOV or Matroska/WebM; `ffprobe` then reads only the local file (protocol whitelist `file`), with a CPU
limit and a 30 s timeout; the result must have an H.264/HEVC/VP8/VP9/AV1/MPEG-4/ProRes video track, an audio
track, a size within 16–4096 px and a length between 1 s and the plan's cap (free 120 s, pro 300 s,
business 1800 s). The video track must last as long as the file says (within 1.5 s or 10%); a file whose header
claims more than its video holds is rejected here, before any job is queued. An audio track that ends before the
video is accepted, and the captioning job fills the rest with silence. `200` — `status: "ready"` with
`duration_ms`, `width`, `height`. `422` — rejected (the reason is
in `detail` and in the upload's `error`; the file is deleted). `409` — not all bytes received yet, or another
`complete` call is still checking the file (status `completing`; poll `GET` until it is `ready` or `rejected`).
A native FLAC original starts with `fLaC` and contains exactly one FLAC audio stream. The other accepted audio
families are WAV (`RIFF…WAVE`), MP3 (`ID3` or an MPEG frame sync) and M4A (`ftyp`). Studio probes the
container and codec, and requires an 8–192 kHz sample rate, 1–8 channels and a duration from 1 s through
`max_duration_s`. Studio treats embedded FLAC cover art as metadata and renders the project as audio. Drive music imports require audio without artwork streams.
If the check fails for a reason that is not the file's (for example the object store is down) the upload goes
back to `pending` and `complete` can be called again; a check interrupted by a crash is returned to `pending`
by the worker's sweep after an hour.

### `DELETE /v1/uploads/{upload_id}`

Delete the uploaded file (status becomes `deleted`). `409` while a queued or running job uses it (as its source
video or its voiceover), or while its
content check is running.

### `GET /v1/jobs/{job_id}`

Fetch one job.

Parameters: `Authorization` header; path `job_id` (string, uuid).

Responses: `200` — `JobOut`; `422` — validation error (e.g. malformed uuid).

```bash
curl -s -H "Authorization: Bearer $KEY" "$BASE/v1/jobs/$JOB_ID"
```

### `GET /v1/jobs/{job_id}/events`

Stream live stage, progress, and terminal events for one job as Server-Sent Events (`text/event-stream`).
Auth and tenant isolation match `GET /v1/jobs/{job_id}` (`401` on bad key, `404` for unknown or another tenant's job,
`422` on malformed uuid, `429` on read rate limit). The server releases its database connection immediately after
authorizing and snapshotting the job, so no pooled database connection is held while streaming.

Events are published from workers into a bounded per-job Redis stream (`XADD` with `MAXLEN`) and Redis pub/sub channel:

- Event types: `job.queued`, `job.running`, `job.stage`, `job.progress`, `job.succeeded`, `job.failed`, `job.cancelled`.
- Each frame carries `id: <redis stream id>` (when from Redis), `event: <type>`, and JSON `data` with
  `event`, `job_id`, `status`, `stage`, `progress`, `detail`, `error`, `result`, and `timestamp`.
- A comment heartbeat (`: heartbeat`) is sent every 15 seconds while idle to keep proxies and connections alive.
- The stream closes automatically once a terminal event (`job.succeeded`, `job.failed`, or `job.cancelled`) is emitted,
  or immediately with a terminal event if the job is already finished when the client connects.
- Pass `Last-Event-ID: <id>` to resume after a disconnect; missed events are replayed in order from the bounded Redis
  stream before live pub/sub events continue without duplicates.

```bash
curl -N -H "Authorization: Bearer $KEY" -H "Accept: text/event-stream" "$BASE/v1/jobs/$JOB_ID/events"
```

### `POST /v1/jobs/{job_id}/cancel`

Request cancellation of a job that has not finished. The response is the job's current
state; poll `GET /v1/jobs/{job_id}` until `status` is `cancelled` — or the job finishes
first. No request body.

Parameters: `Authorization` header; path `job_id` (string, uuid).

Responses: `200` — `JobOut`; `422` — validation error.

```bash
curl -s -X POST -H "Authorization: Bearer $KEY" "$BASE/v1/jobs/$JOB_ID/cancel"
```

### `POST /v1/jobs/{job_id}/requeue`

Requeue a quarantined dead-letter job owned by the authenticated tenant with a fresh
attempt budget (`attempts: 0`, `status: "queued"`, `quarantined: false`, and incremented
`quarantine.requeued_count`).

Parameters: `Authorization` header; path `job_id` (string, uuid). Optional JSON body:
`{"reason": "<string up to 500 chars>"}` recorded in `quarantine.requeue_reason`.

Responses: `202` — `JobOut`; `404` — job not found or owned by another tenant; `409` — job
is not quarantined or its files were purged; `422` — validation error; `503` — storage or
job queue unavailable.

```bash
curl -s -X POST -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"reason":"worker memory raised"}' "$BASE/v1/jobs/$JOB_ID/requeue"
```

### `POST /v1/batches`

Queue one job per topic. Unlike `POST /v1/jobs`, a batch is not refused at the
concurrency limit: workers start at most the plan's limit at once and the rest wait in
the queue (see [Concurrency limit](#concurrency-limit)). A batch that would exceed the
queue cap (ten times the concurrency limit, counting jobs already unfinished) or the
monthly budget is rejected whole with `429` and no `Retry-After`.

Parameters: `Authorization` header.

Request body (`application/json`, required) — `BatchCreate`:

| Field | Type | Required | Constraints / default |
|---|---|---|---|
| `name` | string | yes | 1–200 characters |
| `topics` | array of strings | yes | 1–50 items |
| `template` | string | no | Defaults to `"bold"`; built-in template, tenant custom template, or `"auto"` |
| `voice` | string | no | As in `POST /v1/jobs`; applied to every job |
| `speed` | number | no | 0.7–1.3, as in `POST /v1/jobs`; applied to every job |
| `visuals` | string | no | `"ai"` or `"stock"`, as in `POST /v1/jobs`; applied to every job (`422` on any other value) |
| `transition` | string | no | Scene transition id as in `POST /v1/jobs` (default `"auto"`) |
| `effects` | boolean | no | Effects pack toggle (default `true`) |
| `music` | string | no | Music bed track id or `"none"` |
| `caption_style` | string | no | Caption style id from `GET /v1/caption-styles` |
| `caption_font` | string (uuid) | no | Tenant caption font id from `GET /v1/caption-fonts` (404 cross-tenant) |
| `caption_emoji` | boolean | no | Keyword icons toggle (requires `caption_style`) |
| `preset_id` | string (uuid) | no | Saved preset UUID from `POST /v1/presets` or `POST /v1/jobs/{id}/preset` (404 cross-tenant or wrong kind); fills unset batch fields while explicit request fields win |
| `brand_kit_id` | string (uuid) | no | Saved brand kit UUID (404 cross-tenant or wrong kind); fills caption defaults after `preset_id` |

Responses: `202` — `BatchOut`; `404` — unknown or cross-tenant `preset_id`, `brand_kit_id`, `caption_font`, or custom `template`; `422` — validation error (including an unknown voice or unknown template); `429` — queue cap or
monthly budget (`detail` says which).

`BatchOut` fields:

| Field | Type | Description |
|---|---|---|
| `id` | string (uuid) | Batch identifier |
| `name` | string | Batch name |
| `template` | string | Template applied to every job in the batch; `"auto"` resolves once to the recommended template |
| `created_at` | string (date-time) | Creation time |
| `counts` | object | Maps each job status to the number of jobs in that status |
| `progress` | number | Aggregate progress of the batch's jobs |
| `jobs` | array of `JobOut` | The batch's jobs |

```bash
curl -s -X POST "$BASE/v1/batches" \
  -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{"name": "ocean-week",
       "topics": ["octopus escapes", "anglerfish lure", "mantis shrimp punch"],
       "template": "bold"}'
```

### `GET /v1/batches/{batch_id}`

Fetch a batch with refreshed counts, progress and job states.

Parameters: `Authorization` header; path `batch_id` (string, uuid).

Responses: `200` — `BatchOut`; `422` — validation error.

```bash
curl -s -H "Authorization: Bearer $KEY" "$BASE/v1/batches/$BATCH_ID"
```

### `POST /v1/jobs/{job_id}/edits`

Re-render a finished job with edited captions as a new job; script, media and narration
are reused. The source job must have finished, and the new job's `source_job_id` records
the original.

Parameters: `Authorization` header; path `job_id` (string, uuid) — the finished job.

Request body (`application/json`, required) — `EditRequest`:

| Field | Type | Required | Constraints / default |
|---|---|---|---|
| `captions` | array of `CaptionEdit` | yes | 1–500 items, applied atomically |
| `caption_style` | `CaptionStyle` or null | no | Whole-track caption-style replacement. Colours are `#RRGGBB` or `#RRGGBBAA`; anything else is `422` |

`CaptionEdit` — `index` selects the caption and each optional field overrides one aspect
of it; at least one optional field must be set. `text` is whitespace-collapsed before use.

| Field | Type | Required | Notes |
|---|---|---|---|
| `index` | integer ≥ 0 | yes | Caption selector (0 is the first caption) |
| `text` | string or null | no | Replacement caption text |
| `start_ms` | integer or null | no | New start time, in milliseconds |
| `duration_ms` | integer ≥ 1 or null | no | New duration, in milliseconds |

`CaptionStyle` (all fields optional; defaults shown):

| Field | Type | Constraints | Default |
|---|---|---|---|
| `font_size` | integer | 16–200 | 68 |
| `text_color` | string | color value | `#FFFFFF` |
| `stroke_color` | string | color value | `#000000` |
| `stroke_width` | integer | 0–20 | 6 |
| `box_color` | string or null | color value; null disables the box | `#000000A0` |
| `max_width_ratio` | number | greater than 0.2, at most 1 | 0.86 |
| `y_ratio` | number | 0–1 | 0.72 |

Responses: `202` — `JobOut` for the new, queued job; `422` — validation error; `429` — concurrency limit
(`"concurrency limit reached"`, `Retry-After: 30`; see [Concurrency limit](#concurrency-limit)) or quota.

```bash
curl -s -X POST "$BASE/v1/jobs/$JOB_ID/edits" \
  -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{"captions": [{"index": 0, "text": "Octopuses are escape artists"}],
       "caption_style": {"font_size": 72, "y_ratio": 0.8}}'
```

### `GET /v1/jobs/{job_id}/scenes`

List the ordered visual scenes, assets, timings, camera motion, provenance, and scene-local
captions for a succeeded topic/script job.

Parameters: `Authorization` header; path `job_id` (string, uuid).

Responses: `200` — `JobScenesOut` (`job_id`, `duration_ms`, `width`, `height`, `fps`, `scenes[]`);
`404` — job not found or owned by another tenant; `409` — job has not succeeded, has been purged,
or is an uploaded-video captioning job.

```bash
curl -s -H "Authorization: Bearer $KEY" "$BASE/v1/jobs/$JOB_ID/scenes"
```

### `POST /v1/jobs/{job_id}/scenes`

Apply one or more atomic scene-level edits (`reorder`, `replace`, `regenerate`) to a finished job
and queue a new child job (`source_job_id` points to the parent). Every unchanged asset (visuals,
narration, stage metadata) is hardlinked into the child job with SHA-256 verification and never
regenerated. Appends a cryptographically chained entry to the root job's version history.

Parameters: `Authorization` header; path `job_id` (string, uuid).

Request body (`application/json`, required) — `HttpSceneEditRequest`:

| Field | Type | Required | Constraints / default |
|---|---|---|---|
| `ops` | array of `HttpSceneEditOp` | yes | 1–100 ops applied sequentially (`reorder`, `replace`, `regenerate`) |

Supported op shapes:

- `{"op": "reorder", "order": [2, 0, 1]}` — permute scenes `0..N-1`, shifting scene-local audio,
  captions (and word timings), cards, and internal `CutFx` boundaries while keeping full-timeline
  tracks intact.
- `{"op": "replace", "scene_index": 1, "upload_id": "<uuid>", "motion": "zoom_out"}` — swap one
  scene's visual with a tenant-owned `ready` image or video upload (other tenant's or deleted
  upload returns `404`; non-ready upload returns `409`; audio/unsupported upload returns `422`).
- `{"op": "regenerate", "scene_index": 2, "prompt": "Neon skyline", "motion": "zoom_in"}` —
  regenerate only that scene's visual media from the new prompt via the configured media provider.

Responses: `202` — `JobOut` for the queued child job (records `options.scene_edit` and, once
succeeded, `result.scene_edit`); `404` — job or upload not found or owned by another tenant;
`409` — job not succeeded, upload not ready, or tampered lineage; `422` — validation error;
`429` — concurrency limit or quota exceeded; `503` — storage or media provider unavailable.

```bash
curl -s -X POST "$BASE/v1/jobs/$JOB_ID/scenes" \
  -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{"ops": [{"op": "reorder", "order": [2, 0, 1]},
               {"op": "replace", "scene_index": 1, "upload_id": "'"$UPLOAD_ID"'"},
               {"op": "regenerate", "scene_index": 2, "prompt": "Emerald studio horizon grid"}]}'
```

### `GET /v1/jobs/{job_id}/versions`

Return the ordered version history (`v1..vK`) for a job and its edited child jobs, verifying the
tamper-evident `scene_versions.json` hash chain and each version's `timeline.json` SHA-256.
Calling this endpoint on any job in the lineage chain (root, child, or grandchild) returns the
complete history for that family.

Parameters: `Authorization` header; path `job_id` (string, uuid).

Responses: `200` — `JobVersionsOut` (`job_id`, `root_job_id`, `hash_chain_verified`, `versions[]`);
`404` — job not found or owned by another tenant; `409` — version hash chain or timeline digest
integrity failure.

```bash
curl -s -H "Authorization: Bearer $KEY" "$BASE/v1/jobs/$JOB_ID/versions"
```

### `POST /v1/jobs/{job_id}/translations`

Re-render a finished job with its captions in another language, as a new job. The speech
does not change: this is subtitles, not dubbing. Works on generated and uploaded videos,
and the new job's `source_job_id` records the original. It counts against the plan's job
limits like any other job.

Parameters: `Authorization` header; path `job_id` (string, uuid) — the finished job.

Request body (`application/json`, required) — `TranslationCreate`:

| Field | Type | Required | Constraints / default |
|---|---|---|---|
| `language` | string | yes | One of `cs da de el en es fi fr hu it nl no pl pt ro ru sv tr uk`. The caption font has no Chinese, Japanese or Korean letters, and cannot shape Arabic or Hebrew, so those are refused rather than drawn wrong |
| `captions` | array of string | no | Your own translation: one line per caption, each 1–200 characters. Without it the server's script model writes the lines |
| `hook` | string or null | no | Max 80 characters. Your translation of an uploaded video's hook title, used only with `captions`. Without it the hook stays as it is |

A model translation is not checked by a person. The finished job's `result.caption_language`
holds the new language. The title, description and hashtags stay in the original language.

Errors: `404` not this tenant's job; `409` job not succeeded, no captions, or the uploaded
source was deleted; `410` files purged; `422` unknown language, the captions are already in
that language, line count differs from the video's captions, the video was fact-checked
(a translation has not been checked), or the server has no model and `captions` is missing;
`429` over the plan's limits; `503` the model failed (nothing was charged, try again).

```bash
curl -s -X POST "$BASE/v1/jobs/$JOB_ID/translations" \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"language": "es"}'
```

### `GET /v1/exports/capabilities`

Return the authenticated tenant's plan-scoped export limits: `plan`, `max_export_resolution` (`1080p` on `free`, `1440p` on `pro`, `2160p` on `business`, overridable via `VS_MAX_EXPORT_RESOLUTION_<PLAN>`), `allowed_resolutions`, `allowed_fps`, `max_video_seconds` (`60` / `600` / `1800`, overridable via `VS_MAX_VIDEO_SECONDS_<PLAN>`), `max_upload_seconds`, `monthly_render_seconds`, and the full `presets` dimension matrix (`vertical`, `portrait45`, `square`, `landscape` × `1080p` / `1440p` / `2160p` with `width`, `height`, and `allowed`).

Responses: `200` — JSON capabilities object; `401` — missing or invalid key.

```bash
curl -s -H "Authorization: Bearer $KEY" "$BASE/v1/exports/capabilities"
```

### `POST /v1/jobs/{job_id}/exports`

Re-render a **succeeded** job at another aspect ratio, resolution (`1080p`, `1440p` / 2K on `pro`+, `2160p` / 4K on `business`), and/or frame rate as a new child job, with optional animated GIF preview and chroma-key green-screen captions-only MP4. The script, visuals and narration are reused; visuals are re-cropped/scaled and captions scale proportionally above 1080p.

Request body:

| field | type | notes |
|---|---|---|
| `preset` | string | `vertical` / `portrait` (9:16), `portrait45` (4:5), `square` (1:1) or `landscape` (16:9); default `vertical` |
| `resolution` | string | `1080p` (default, all plans), `1440p` / `2k` (`pro` and `business`: 1440×2560 vertical, 1440×1800 4:5, 1440×1440 square, 2560×1440 landscape), or `2160p` / `4k` (`business`: 2160×3840 vertical, 2160×2700 4:5, 2160×2160 square, 3840×2160 landscape). Disallowed plan receives `403 Forbidden`; invalid tier receives `422` |
| `fps` | integer | `30` (default) or `60` (`60` fps requires a paid plan — `pro` or `business`; `free` plan receives `403 Forbidden`) |
| `include_gif` | boolean | Optional (default `false`): also render an animated Lanczos palette GIF (`preview.gif`) |
| `gif_width` | integer | Even pixel width for `preview.gif` (`64`–`1920`, default `540`) |
| `gif_fps` | integer | Frame rate for `preview.gif` (`1`–`30`, default `15`) |
| `gif_max_duration_ms` | integer | Maximum GIF duration in ms (`1`–`60000`, default `15000`) |
| `include_greenscreen_captions` | boolean | Optional (default `false`): also render a caption-only chroma-key MP4 (`captions_greenscreen.mp4`) |
| `chroma_hex` | string | Solid `#RRGGBB` chroma background color for `captions_greenscreen.mp4` (default `#00FF00`) |

Responses: `202` with the child `JobOut` (`source_job_id` = the parent, `options.export_resolution` set), `403` (60 fps or 1440p/2160p requested on a plan that does not allow it), `404` (not your job — checked before plan gating), `409` (parent not
succeeded), `422` (unknown preset, resolution or invalid option), `429` (concurrency limit, quota or rate limit — see
[Concurrency limit](#concurrency-limit)).

```bash
curl -X POST localhost:8080/v1/jobs/$JOB_ID/exports -H "Authorization: Bearer $KEY" \
     -H 'Content-Type: application/json' \
     -d '{"preset":"landscape","resolution":"2160p","fps":60,"include_gif":true,"include_greenscreen_captions":true}'
```

### `POST /v1/jobs/{job_id}/purge`

Deletes a finished job's files (video, captions, timeline, metadata.json, cover.jpg, source media, narration) from the server after the user
confirms they downloaded the video. Body: `{"confirm_downloaded": true}`; anything else is 422. Returns the job
with `purged_at` set. Idempotent: purging again returns the same `purged_at`. A queued or running job is 409.
Afterwards `GET /files`, edits and exports of that job answer **410 Gone**; the job record itself stays (status,
timings, usage). Video Studio does not keep videos after the download is confirmed.

### `GET /v1/jobs/{job_id}/files`

Signed download links to a job's artifacts; call it once the job has
`status` `succeeded`.

Parameters: `Authorization` header; path `job_id` (string, uuid).

Responses: `200` — `DownloadLinks`; `422` — validation error.

| Field | Type | Description |
|---|---|---|
| `expires_in` | integer | Seconds the signed links remain valid |
| `files` | object | Maps a file name to its signed `GET /v1/media/{token}` URL |

Every job has `output.mp4`, `captions.srt`, `captions.vtt` (WebVTT) and `timeline.json`. Export jobs with
`include_gif: true` also include `preview.gif` (`image/gif`), and export jobs with `include_greenscreen_captions: true`
also include `captions_greenscreen.mp4` (`video/mp4`, chroma-key caption-only render). Medical/peptide videos made with the research
guardrails (docs/research/README.md) also have `research.json` (the fact sheet: claims, sources, evidence levels,
FDA status), `verification.json` (the verifier report per sentence, and token usage and cost per step) and
`description.txt` (title, disclaimer, regulatory status and every source with its URL, for a post description).

Every job that succeeds (topic, script, upload-caption, edit and export jobs) also has an upload bundle:

- `metadata.json` — `title` (at most 100 characters), `description`, `hashtags` (3-8, each `#word`), `source`
  (`llm` or `fallback`), `medical`, and `cover` (the frame used, the font, the title's `text_box` and the
  `safe_zone`, both `[left, top, right, bottom]` in pixels). With `source: "llm"` it also has `usage` (provider,
  model, tokens, `cost_usd`); a reply that was not used is named in `llm_rejected`.
- `cover.jpg` — a frame of the video at the video's size (1080x1920 for Shorts) with the title drawn in the
  template's caption font, inside the Shorts safe zone (14% left/right, 12% top, 25% bottom stay clear). The frame
  is the first scene's visual, or for an uploaded video a moment with no caption on screen.

The text comes from one short call to the configured script LLM (`VS_SCRIPT_PROVIDER=openrouter` or
`openai_compatible`), capped at `VS_METADATA_MAX_USD_PER_JOB` (default 0.02; 0 turns the call off, as does
`VS_METADATA_LLM=off`). Without an LLM, or when its reply fails the checks, a deterministic fallback is used: the
title from the script title, the description from the script's first sentences (quoted as written), hashtags from
the search terms. LLM text may not break the research content rules (doses, protocols, cure claims, treatment
advice), may not add a number the script does not state, and may not bring in a medical subject. Medical videos
never use the LLM: their description quotes the fact-checked script, then the disclaimer, regulatory status and
sources from `description.txt`. An edit keeps its parent's `metadata.json` and draws a new cover. Jobs finished
before this bundle existed have neither file. `POST /purge` deletes both with the rest of the job's files.

Links expire after `expires_in` seconds — fetch fresh ones when they do. They carry no
API key, so anyone holding an unexpired link can download the artifact; treat them as
secrets and avoid logging them.

```bash
curl -s -H "Authorization: Bearer $KEY" "$BASE/v1/jobs/$JOB_ID/files"
```

### `POST /v1/billing/checkout`

Start a Polar (default, `VS_PAYMENTS_PROVIDER=polar`) or Stripe (`VS_PAYMENTS_PROVIDER=stripe`) checkout session for a
paid plan or commercial license (`{"plan": "creator" | "creator_annual" | "pro" | "pro_annual" | "business" |
"business_annual" | "self_hosted", "interval": "month" | "year"}`). Polar returns a hosted checkout URL whose
`success_url` routes to `/welcome?checkout_id={CHECKOUT_ID}`. Stripe creates the tenant's Stripe customer once and
resolves the configured price or lookup key. `422` for other plans, `503` when billing is not configured, `502/503`
for provider errors.

### `POST /v1/billing/topup`

Start a one-time Polar hosted checkout session for a credit top-up pack (`{"pack": "topup_s" | "topup_m" | "topup_l"}`,
aliases `s`, `m`, `l`, `starter`, `studio`, `agency`; optional relative `success_path` and `cancel_path`). Owner role
required. Returns `{"url", "checkout_id", "provider": "polar", "pack", "credits", "ai_allowance_usd",
"bonus_render_seconds"}`. `422` for unknown packs, `400` when provider is not `polar`, `503` when Polar or the pack's
product ID is not configured.

### `POST /v1/billing/public-checkout`

Start a Polar hosted checkout without requiring an account form beforehand (`{"plan": "creator" | "creator_annual" |
"pro" | "pro_annual" | "business" | "business_annual" | "self_hosted"}`, optional `interval`, `customer_email`, and
relative `success_path`). IP rate-limited. Returns `{"url", "checkout_id", "provider": "polar", "plan"}`.
Requires `VS_PAYMENTS_PROVIDER=polar`; returns `503` when Polar is unconfigured.

### `POST /v1/billing/portal`

Returns `{"url": ...}` for the active provider's customer portal (Polar customer session or Stripe billing portal) to
manage or cancel a subscription. `409` before the first checkout.

### `POST /v1/billing/webhook`

Stripe webhook endpoint (no API key; authenticated by the `Stripe-Signature` header, 5-minute tolerance).
Subscription created/updated (active, trialing) set the tenant's plan from the price lookup key; deleted, canceled,
unpaid or incomplete_expired set it back to `free`; past_due keeps the current plan. `400` on a bad signature.

### `POST /v1/billing/polar/webhook`

Polar Standard Webhooks endpoint (no API key; authenticated by `webhook-id`, `webhook-timestamp`, and
`webhook-signature` HMAC-SHA256 verified against `VS_POLAR_WEBHOOK_SECRET` / `POLAR_WEBHOOK_SECRET`). Deduplicates
every delivery atomically in `billing_webhook_events`. Handles `order.paid`,
`subscription.created|updated|active|canceled|revoked`, and `order.refunded` / `refund.created` to provision or update
the tenant, plan entitlements, quotas, and `polar_customer_id`. Returns `401` on missing/bad signature, `200` with
`replayed: true` on duplicate deliveries, and `404` on explicit cross-tenant mismatch.

### `POST /v1/experiments`

A/B test templates on one topic. Body: `{"topic": str (3-500), "templates": [2-4 distinct template ids]}`.
Creates one job per variant (keys `A`-`D`) and returns the experiment with its variants and results. `422` for
invalid templates, `429` when the monthly budget is spent.

### `POST /v1/experiments/{experiment_id}/observations`

Record performance for one variant: `{"variant": "A"-"D", "impressions", "views" (<= impressions),
"watch_seconds", "likes"}` (all >= 0). Returns `201` with the updated experiment. `404` for other tenants' experiments,
`422` for unknown variants or inconsistent numbers.

### `GET /v1/experiments/{experiment_id}`

Variants (template, job id, status) and `results`: per-variant totals, view rate, average watch time, like rate,
and a `winner` only when every variant has >= 100 impressions and the leader's view rate beats the runner-up with
a two-proportion z-test p < 0.05 (`z` and `p` are reported); otherwise `winner` is null with a `reason`. Combines
manual observations with impression-backed synced platform metrics (`auto_sync_observation_count`,
`manual_observation_count`, `synced_post_totals`, and linked `publications`).

### `GET /v1/experiments/{experiment_id}/publications`

List published posts linked to an experiment's variants (auto-matched by variant `job_id` or explicitly bound)
together with their synced per-post views, watch time, engagement, and honest CTR. Returns `404` for another
tenant's experiment.

### `POST /v1/experiments/{experiment_id}/publications`

Explicitly bind a tenant-owned publication (`publication_id`) to one variant (`variant`: `A`–`D`) of a tenant-owned
experiment, backfilling any existing daily snapshots into the experiment. Returns `201` with the binding, `404` if
either the experiment or publication belongs to another tenant, or `422` for an unknown variant or conflicting binding.

### `POST /v1/experiments/{experiment_id}/sync-analytics`

Pull daily metrics from YouTube Analytics API v2 (and TikTok/Instagram) for all published variants of an experiment,
updating daily snapshots idempotently while preserving manual observations, and returning the refreshed `experiment`
summary (including statistical winner convergence). Requires `approve_live_pull: true` (or `dry_run: true` to preview
targets with zero external calls). Returns `404` for another tenant's experiment.

### `GET /v1/recommendations`

Recommends a default template from this tenant's own A/B experiments. Only experiments with a significant
`winner` add evidence; each adds weight `0.5 ** (age_days / half_life_days)` to its winning template, where age
is measured from the experiment's latest observation. The highest weight wins; ties go to the higher pooled view
rate, then the template id. `confidence` is `none` (no significant experiment; `template` is the default `bold`
and `reason` says why), `low` (total weight <= 1), `medium` (<= 2.5) or `high`. `scores` gives per-template
`win_weight`, `wins`, `tried` (lost a significant experiment), `impressions`, `views`, `experiments` and
`pooled_view_rate`.

Parameters: query `half_life_days` (number, > 0, <= 365, default 30).

### `POST /v1/media`

Upload a reusable image (`PNG`, `JPEG`, `WebP`), video clip (`MP4`, `MOV`, `WebM`, `MKV`), RGBA logo (`PNG`, `WebP`), or background music track (`WAV`, `MP3`, `M4A`, `FLAC`) to the authenticated tenant's media library. Files are validated by magic bytes plus Pillow (<= 4096 px, <= 25 MP) or isolated `ffprobe`, stored under the strict UUID-only tenant object key `tenants/<tenant_id>/media/<media_id>/source` (synced to configured S3-compatible object storage), and gated by per-plan file-size (`413`), duration (`422`), item-count (`429`), and total tenant library storage (`429`) limits.

Parameters: `Authorization` header; `multipart/form-data` fields:
- `file` (file, required): media bytes
- `category` (string, required): `image`, `clip`, `logo`, or `music`
- `rights_attested` (boolean, required): must be `true` (`422` otherwise)
- `license_basis` (string, optional, default `"customer-owned"`): `customer-owned`, `cleared-commercial-license`, or `public-domain`
- `attested_by` (string, optional): principal attesting rights (defaults to the authenticated API key or user; empty string is `422`)
- `attested_at` (string, optional): ISO-8601 timezone-aware timestamp (defaults to UTC now; naive timestamp is `422`)
- `attribution` (string, optional): author/credit string stored in provenance
- `tags` (string, optional): comma-separated tags for reuse lookup
- `filename` (string, optional): display filename override

Responses: `201` — `MediaItemOut` (includes `media_id`, `object_key`, `sha256`, media dimensions/duration/codecs, `attestation`, and canonical `provenance`); `413` — exceeds plan file-size limit; `422` — missing/invalid rights attestation or invalid media; `429` — exceeds plan item-count or total storage quota.

```bash
curl -s -X POST "$BASE/v1/media" -H "Authorization: Bearer $KEY" \
  -F file=@brand-logo.png -F category=logo -F rights_attested=true \
  -F license_basis=customer-owned -F attested_by="Jane Doe" -F tags="brand,watermark"
```

### `GET /v1/media`

List ready items in the authenticated tenant's media library, newest first.

Parameters: `Authorization` header; optional query `category` (`image`, `clip`, `logo`, `music`), `tag`, `q` (filename substring), `limit` (1–200, default 50), `offset` (>= 0, default 0).

Responses: `200` — array of `MediaItemOut`.

### `GET /v1/media/items/{media_id}`

Inspect one owned media library asset, including its `object_key`, `sha256`, `attestation`, and `provenance`.

Parameters: `Authorization` header; path `media_id` (uuid).

Responses: `200` — `MediaItemOut`; `404` — unknown, deleted, or another tenant's asset.

### `GET /v1/media/items/{media_id}/content`

Download the verified original bytes of an owned media library asset (checking stored SHA-256 and recovering from object storage on cold local cache).

Parameters: `Authorization` header; path `media_id` (uuid).

Responses: `200` — media bytes with verified `Content-Type`; `404` — unknown, deleted, tampered, or another tenant's asset.

### `DELETE /v1/media/items/{media_id}`

Soft-delete an owned media library asset, unlink its local cached file, and purge its `tenants/<tenant_id>/media/<media_id>/` prefix from object storage.

Parameters: `Authorization` header; path `media_id` (uuid).

Responses: `200` — `{"deleted": true, "media_id": "<uuid>"}`; `404` — unknown, already deleted, or another tenant's asset.

### `GET /v1/media/resolve`

Resolve the newest owned media library asset matching a required `category` and optional `name` or `tag` filter. Returns `404` when no matching asset belongs to the authenticated tenant.

Parameters: `Authorization` header; query `category` (`image|clip|logo|music|transition|overlay|sound_effect|intro|outro|watermark`, required), `name` (optional), `tag` (optional).

Responses: `200` — resolved `MediaItemOut`; `404` — no matching owned asset; `422` — missing or invalid `category`.

### `GET /v1/media/{token}`

Download one artifact. `token` is the signed token at the end of a files URL; no
`Authorization` header is used — the token itself is the credential, valid for as long
as the link it came from.

Parameters: path `token` (string) — required; no API key.

Responses: `200` — the requested artifact (the schema declares no specific shape);
`422` — validation error.

```bash
curl -fL -o video.mp4 "$VIDEO_URL"
```

### `POST /v1/graphql`

GraphQL over the same handlers as the REST routes: one request can read and change several
resources. It uses the same `Authorization` API key, the same tenant isolation and the same
rate limits (a POST is charged to the `write` bucket). Body: `{"query": "...", "variables": {...}}`.

The full schema covers jobs, agent runs, assets, channels and usage. See the [GraphQL](#graphql)
section below and the SDL in `docs/graphql/schema.graphql`. Field names are camelCase (`createdAt`).

Responses: `200` — GraphQL result; `401` — missing or invalid key; `429` — rate limit.

### `GET /v1/graphql`

The same endpoint for read-only queries passed as `?query=...` (charged to the `read`
bucket). Mutations are refused over GET. Needs the `Authorization` header.


## Social platforms (TikTok, Instagram Reels, X, LinkedIn)

Each channel can hold one account per social platform: TikTok, Instagram, X and LinkedIn (VS-07-010, VS-09-001). Posts
to them use the same records, review, dedupe and worker as YouTube; `platform` on the record says where it goes.
Official APIs only: TikTok Content Posting API, Instagram Graph API (Reels), X API v2, and LinkedIn Community
Management API. No browser automation. See [docs/PUBLICATIONS.md](PUBLICATIONS.md#social-platforms-tiktok-instagram-reels-x-linkedin).

### `GET /v1/channels/{profile_id}/platforms`

List the channel's connected social platform accounts. Never returns a token.

### `GET /v1/channels/{profile_id}/platforms/{platform}`

Inspect one connected social platform account (`tiktok`, `instagram`, `x` or `linkedin`); `404` if not connected or cross-tenant.

### `PUT /v1/channels/{profile_id}/platforms/{platform}`

Body: `{"account_name": str, "account_id"?: str, "access_token": str}`. Connects or replaces the channel's social
platform account. `account_name` is the public handle (TikTok `@name`, 2–24 chars; Instagram username, 1–30 chars;
X handle, 1–15 ASCII letters/digits/`_`; LinkedIn slug, 1–64 chars). `account_id` is required for Instagram (numeric
business account id) and LinkedIn (author URN `urn:li:person:...` or `urn:li:organization:...`), and refused for
TikTok and X. The token is sealed with the tenant's key; a refusal never echoes it. `422` for a bad handle, id or
token.

### `DELETE /v1/channels/{profile_id}/platforms/{platform}`

Disconnects the channel's social platform account. Approved posts then fail at upload (`last_error_kind: destination_changed`)
until you reconnect.

`platform` is `tiktok`, `instagram`, `x` or `linkedin` on these routes; anything else is `422`. Another tenant's
channel is `404` on every route, and no route here returns a token.

Connecting is a credential operation: use the CLI (`video-studio social accounts connect --token-file`), not an agent
tool. Nothing in this API checks the token with the platform at connect time; a bad token fails at upload (`auth`).

## GraphQL

Endpoint: `POST $BASE/v1/graphql` (and `GET` for read-only queries, above). Authenticate with the
same `Authorization: Bearer <API key>` header as the REST routes. A GraphQL request sees exactly
what its key's tenant sees over REST: the same handlers, tenant isolation and rate limits.
Another tenant's resource is reported as `NOT_FOUND`.

Limits, enforced on every operation:

- Depth: at most 8 levels of selection nesting.
- Aliases: at most 20 aliases per operation.

Errors come back in `errors[]` with HTTP `200`. A REST error keeps its message and adds:

- `extensions.code`, one of: `INVALID` (400/422), `UNAUTHENTICATED` (401), `PAYMENT_REQUIRED` (402),
  `FORBIDDEN` (403), `NOT_FOUND` (404), `CONFLICT` (409), `TOO_LARGE` (413), `RATE_LIMITED` (429),
  `SERVER_ERROR` (5xx), or `ERROR` (any other 4xx).
- `extensions.status`, the REST status code.

Argument checks such as `limit` out of range keep their message and have no `code`. Any other
server error is masked to a generic message.

Query, listing the 3 newest jobs' ids and statuses:

```bash
curl -s -X POST -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"query": "{ jobs(limit: 3) { id status createdAt } }"}' "$BASE/v1/graphql"
```

Mutation, cancelling a job:

```bash
curl -s -X POST -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"query": "mutation($id: UUID!) { cancelJob(id: $id) { id status } }", "variables": {"id": "'"$JOB_ID"'"}}' \
  "$BASE/v1/graphql"
```

### `POST /v1/research`

Research a video topic or medical/peptide subject (PubMed, ClinicalTrials.gov, OpenFDA, DailyMed, plus script
synthesis) and return a concise spoken summary, key points, suggested angles, script preview and cited sources.
Body: `{"topic": str (3-500), "mode": "auto" | "general" | "medical"}`. Authenticated with `Authorization: Bearer`.

Every call counts against the plan's monthly script and research budget, failed calls included. Errors: `401`
without a valid key; `422` for a bad body; `429` over the rate limit (`llm` tier) or when the monthly budget is used up
(`Retry-After` set, the research is not run).

### Monthly LLM budget (`POST /v1/scripts`, `POST /v1/research`)

Each plan has a monthly number of paid LLM calls for these two routes. Counts are per tenant, per billing period
(the period starts on the day the tenant was created, as the render quota does). The budget is set in config:
`VS_LLM_CALLS_FREE_MONTHLY` (default 20), `VS_LLM_CALLS_PRO_MONTHLY` (300) and `VS_LLM_CALLS_BUSINESS_MONTHLY` (3000).
When it is used up the route answers `429` with `{"detail": "this plan's monthly budget of N script and research calls
is used up"}` and `Retry-After`, and the provider is not called. A call that fails (for example a `503`) still counts.
Both routes share a `llm` rate tier: a burst of 10, then one call every 10 s per API key.

### `GET /v1/fish-agent/status`

Return the Fish Audio WhatsApp & LiveKit Voice Agent configuration (`configured`, `agent_id`, `voice_id`, `tts_model`,
webhook URLs) and the catalog of Studio voice actions (`research_topic` plus all `agent_tools.TOOLS` entries). See
`docs/FISH_WHATSAPP_AGENT.md`.

### `POST /v1/fish-agent/session`

Mint a short-lived Fish Audio LiveKit WebRTC `SessionToken` for the authenticated tenant without exposing
`VS_FISH_API_KEY` to the browser. Body: `{"client_timezone": str | null, "agent_id": str | null}`. Answers `503` when
`VS_FISH_API_KEY` or the provisioned agent is missing.

### `POST /v1/fish-agent/action`

Unified Studio voice tool gateway (`{"action": str, "arguments": object | string | null, "confirm": bool}`). Dispatches
`research_topic` or any registered Studio agent tool for the authenticated tenant; actions with `needs_grant` require
`confirm: true` (`409` otherwise).

### `POST /v1/fish-agent/webhooks/inbound`

Fish Audio `call.inbound` conversation-init webhook for WhatsApp and telephony calls. Every request must carry a valid
`X-Fish-Webhook-Signature` HMAC-SHA256 (no bearer token): `503` when `VS_FISH_WEBHOOK_SECRET` is unset (fails closed),
`401` when the signature is missing, stale, or wrong. Returns `dynamic_variables` (`caller_number`, `called_number`,
`channel`, `studio_name`).

### `POST /v1/fish-agent/webhooks/events`

Fish Audio post-call (`call.ended`, `call.analyzed`) webhook receiver with `X-Fish-Webhook-Signature` verification (same
`503`/`401` rules as the inbound webhook) and `event_id` deduplication. Seen event ids are stored in the database
(`fish_webhook_events`), so a replay is flagged as a duplicate across workers and restarts. Returns `{"received": true, "duplicate": bool, "event_type": str, "session_id": str}`.

## 3D modeling (Sculta)

Sculta (external GPL-3.0 engine, run as an unmodified pinned subprocess, see [3D.md](3D.md)) evaluates Sculta-Pipe text into GLB, PNG and SVG artifacts. Three.js renders GLB files into deterministic MP4 camera shots. Shots are square (1:1) and silent. All routes need an API key and are tenant-scoped.

### `GET /v1/model3d/status`

Reports whether the Sculta engine and the headless-Chromium shot renderer are available. Returns `sculta` (`available`, `detail`, `pinned_version`, `pinned_tag`, `license`), `shot_renderer` (`available`, `detail`), and the `outputs`, `moves` and `lighting_presets` lists.

### `POST /v1/model3d/eval`

Body: `pipe_source` (required, at most 256 KiB, no NUL bytes), `outputs` (default `["glb","png","svg"]`, at most one mesh format of `glb|obj|stl|3mf|step`, plus `png` and `svg`), `strict` (default `true`), `critique`, `scene`, `view` (`quad|front|back|right|left|top|iso`), `size` (64-2048), `unit` (`m|cm|mm|um|in|ft`), `timeout_s` (up to 300).

Returns `{"ok","runner","inspect","lint","artifacts","sizes","sha256"}`. `artifacts` maps each requested extension to base64 bytes under a `<ext>_b64` key. Non-manifold input under `strict` returns an error.

```bash
curl -s -X POST "$BASE/v1/model3d/eval" -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"pipe_source":"flange = box(4, 2, 0.4)","outputs":["glb"]}'
```

### `POST /v1/model3d/shot`

Body: `glb_b64` (base64 GLB, required), `move` (`turntable|dolly|orbit|reveal`), `lighting` (`studio|dramatic|warm|cool|flat`), `seconds` (up to 60), `width`/`height` (64-1920, even; default 1080x1080), `fps` (1-60), `background` (`#rrggbb`), `timeout_s` (up to 300).

Returns `{"ok","move","lighting","width","height","fps","frames","duration_s","size_bytes","sha256","mp4_b64"}`. The MP4 is H.264 `yuv420p` with no audio track.

## Reusable creative elements

### `POST /v1/creative/elements`

Publish a validated Studio creative design to a tenant library. Send a JSON object with `format_version: 1`,
`library_id`, `title`, `license`, optional `source_url`, the native
`design`, and the design's `reference` object with `design_id`, `revision`,
and `sha256`. The reference is the hash of the normalized Studio design,
including all image hashes. Use the reference emitted by `video-studio creative compositions DESIGN.json`.
`asset_bindings` maps each image identifier in the design or its variable
options to an owned workspace media UUID. Import images through
`POST /v1/descript/jobs/import/drive_media` first. Each source must match the design's
SHA-256 and the creative renderer's image size limits. Source URLs record
provenance and are never fetched by these routes.

A new revision returns `201`. Posting the same manifest returns `200`.
A different manifest with the same library, design ID and revision returns
`409`. To update a design, publish a higher revision and use its new hash.
A tenant can hold up to 128 revisions. Element requests are limited to 160 KiB.

### `GET /v1/creative/elements`

List pinned references, sources, licenses, and available variable names and
types. Filter by `library_id` and paginate with `limit` and `offset`.

### `GET /v1/creative/elements/{library_id}/{design_id}/{revision}`

Export the manifest. To import into another installation, upload the
referenced images there, replace the UUIDs in `asset_bindings`, and post
the manifest. Keep the design and image bytes identical to preserve the
original reference. Expand local layer-group files into the native design
before publishing.

### `POST /v1/creative/elements/{library_id}/{design_id}/{revision}/resolve`

Send `{"sha256":"…","values":{"overrides":[]}}`. Omit `values` to use the
design defaults. The response contains the pinned reference, bound
composition, text, and selected media UUIDs. The route checks asset access
and integrity at resolution. An unavailable image or revision returns
`404`. A revision hash mismatch returns `409`.

A project can retain its exact library ID, design ID, revision and SHA-256
to keep its output stable as new revisions are published. Use an explicit
reference update when the project adopts a newer revision.

## Render a saved creative design

### `POST /v1/creative/renders/estimate`

Validate the same render request as the submission route. The estimate checks
the pinned design and assets, render dimensions, frame options, audio cues, and
plan duration limits. It returns the output format, dimensions, frame count,
frame rate, duration, and quota duration in milliseconds. It creates no job and
reserves no quota. Capacity is checked when you submit the render.

### `POST /v1/creative/renders`

`POST /v1/creative/renders` accepts one published design revision. Send its
`library_id` and complete `reference`, an output `format`, and optional
`values.overrides` using the same values as the element resolve route. The
`Idempotency-Key` header is required and accepts up to 128 visible ASCII characters.
Repeating the same request returns the
original job. Reusing its key with different inputs returns `409`.

| Format | Options | Download |
| --- | --- | --- |
| `png` | `frame` selects a zero-based frame and defaults to 0. Set `transparent` to preserve alpha. | `output.png` |
| `jpeg` | `frame` selects a zero-based opaque frame and defaults to 0. | `output.jpg` |
| `mp4` | Renders the complete design at 240 pixels or more per side and at least 12 fps. Optional `audio` cues use the existing clock. Optional `chunk_frames` (`1..7200`, default `90`) and `concurrency` (`1..16`) enable deterministic parallel frame-range chunk rendering with lossless FFmpeg concat. | `output.mp4`, H.264 with AAC |

An audio cue accepts a ready workspace audio upload UUID as `asset_id`,
its `asset_sha256`, a zero-based `start_frame`, an exclusive `end_frame`,
and optional `gain_db`. The clip plays from the start of the uploaded
audio. A video without cues contains silent AAC. Every input must belong
to the caller's workspace and match its pinned digest.

With an exported creative element manifest in `element.json`, submit one PNG:

```bash
jq '{library_id, reference} + {format: "png", frame: 0}' element.json |
  curl --fail-with-body "$BASE/v1/creative/renders" \
    -H "Authorization: Bearer $KEY" \
    -H "Idempotency-Key: comparison-card-png-1" \
    -H "Content-Type: application/json" --data-binary @-
```

The route returns `202`. Poll `GET /v1/jobs/{id}`, cancel with
`POST /v1/jobs/{id}/cancel`, and fetch expiring signed links from
`GET /v1/jobs/{id}/files` after success. No asset links are available while
a job is queued or running. A still reserves one render second. A video
reserves its composition duration rounded up to a second. A failed or
cancelled job releases its reservation. A verified success records one
render charge and returns the artifact's SHA-256, dimensions and size.

### `POST /v1/creative/renders/benchmark`

Benchmark serial 1-chunk vs deterministic parallel N-chunk headless Chromium
rendering on this server. Accepts optional even `width` (`64..1920`, default
`1080`), `height` (`64..1920`, default `1920`), `fps` (`1..60`, default `30`),
`duration_s` (`0..30`, default `10.0`), `chunk_frames` (`1..1800`, default
`90`), `concurrency` (`1..16`, default `4`), and `verify_hashes` (default
`true`). Returns serial vs parallel elapsed seconds, lossless concat elapsed
seconds, speedup factor, and decoded per-frame MD5 parity across all frames
and chunk seams. Requires a bearer API key; returns `503` if headless Chromium
or FFmpeg is unavailable. See `docs/PARALLEL_RENDER.md`.

## End-to-end walkthrough

Create a job, poll it to completion, fetch the signed links, download. Needs `curl`
and `jq`:

```bash
BASE=https://studio.aividio.com
KEY=your-api-key

# 1) Create the job. Re-running this script with the same Idempotency-Key
#    returns the original job instead of queueing a second one.
JOB_ID=$(curl -s -X POST "$BASE/v1/jobs" \
    -H "Authorization: Bearer $KEY" \
    -H "Idempotency-Key: walkthrough-demo" \
    -H "Content-Type: application/json" \
    -d '{"topic": "Three ways octopuses escape predators", "template": "bold"}' \
  | jq -r .id)

# 2) Poll until a terminal status.
while :; do
  JOB=$(curl -s -H "Authorization: Bearer $KEY" "$BASE/v1/jobs/$JOB_ID")
  STATUS=$(echo "$JOB" | jq -r .status)
  echo "status=$STATUS progress=$(echo "$JOB" | jq -r .progress)"
  case "$STATUS" in
    succeeded) break ;;
    failed|cancelled) echo "$JOB" | jq -r .error >&2; exit 1 ;;
    *) sleep 5 ;;
  esac
done

# 3) Fetch the signed download links.
LINKS=$(curl -s -H "Authorization: Bearer $KEY" "$BASE/v1/jobs/$JOB_ID/files")

# 4) Download — no Authorization header; the signed URL is the credential
#    and stops working once it expires (re-run step 3 for fresh links).
curl -fL -o video.mp4 "$(echo "$LINKS" | jq -r '.files["output.mp4"]')"
```

If step 1 answers `429` with `"concurrency limit reached"`, `jq` prints `null`: your plan's
`max_concurrent_jobs` jobs are still queued or running. Wait for one to finish (or cancel
one), then re-run the script; the `Idempotency-Key` keeps it from creating a duplicate.
For many videos at once, use `POST /v1/batches`, which queues past the limit.

To iterate on the captions afterwards, `POST /v1/jobs/$JOB_ID/edits` and repeat steps
2–4 with the new job's id.

## Python SDK example

`examples/caption_video.py` shows the whole flow with `video_studio.client.Client`: upload, start a caption job,
`client.wait(job_id)` (polls until `succeeded`, raises `ClientError` on `failed`/`cancelled`/timeout), then download
every file from `client.files(job_id)`. Run: `VS_API_URL=... VS_API_KEY=... python examples/caption_video.py talk.mp4 out/`.

### `POST /v1/creative/batches`

Submit up to 100 data-bound renders of one saved creative design. Send the workspace key
and an `Idempotency-Key`. The request contains a `name`, a `render` object with the same
inputs as `POST /v1/creative/renders`, `data_format` (`csv` or `json`), and `data`
with the UTF-8 contents of a CSV file or JSON array of row objects. The dataset is limited
to 1 MiB. The enclosing request is limited to 2 MiB plus the single-render request allowance.

For example, use `"data":"headline\nFirst frame\nSecond frame\n"` with
`"data_format":"csv"` and `"bindings":["title=headline"]` to populate the design's
`title` text slot. If bindings are omitted, column and text slot names must match.
JSON numbers retain their written precision. Each acceptable row queues a job with the
same immutable design revision, still or video settings, image references, and audio
cues. Rows with missing, invalid, or oversized bound values appear as `rejected` in
input order. A dataset with zero acceptable rows returns 422.

The 202 response contains the batch ID, status, counts, and one-based row results.
Accepted rows share one quota decision. Insufficient capacity returns 429 before any jobs
are created. Replaying the same request returns the existing batch and its current state.
Reusing the key with different input returns 409. Identical keys are independent across
workspaces.

Set `webhook_url` to receive terminal events for the accepted jobs. Create a workspace
signing secret with `POST /v1/webhooks/secret` first. Only public HTTPS targets are
accepted. Deliveries include `job.batch_id`, a stable `X-VS-Delivery` ID, and a signed
timestamp. Deduplicate by delivery ID and use the authenticated job files endpoint to
obtain signed download links. Failed deliveries use the existing bounded retry schedule.
Rejected rows have no job or webhook event.

### `GET /v1/creative/batches`

List workspace-owned creative batches, newest first. Use `limit` (1 to 100) and an
optional `before` timestamp. Each entry has `id`, `name`, `created_at`, and `row_count`.

### `GET /v1/creative/batches/{batch_id}`

Get batch status and each row. A batch is `completed` when every accepted job is
terminal, including batches with failed, cancelled, or rejected rows. Use each job ID
to retrieve or renew signed output links at `GET /v1/jobs/{job_id}/files`. Output files
follow the existing workspace storage policy and the signed link lifetime applies to
each issued URL. Confirmed cleanup at `POST /v1/jobs/{job_id}/purge` removes the
files while retaining the job and its usage record.

### `POST /v1/creative/batches/{batch_id}/cancel`

Cancel queued variants and request cancellation of running variants. Poll the batch for
final statuses. A repeated cancel returns the current state. Terminal jobs and their
artifacts remain accessible through their own job and file endpoints.

### Render clients

Submit the JSON request bodies above with the Python client or CLI. Keep the saved
design reference and idempotency key for each repeated request. Keep CSV or JSON
row data as text in `data` so the server can preserve the original number spelling.

```python
import json
from pathlib import Path
from video_studio.client import Client, ClientConfig

studio = Client(ClientConfig.load())
request = json.loads(Path("batch-request.json").read_text())
batch = studio.submit_creative_batch(request, idempotency_key="departure-cards-1")
status = studio.creative_batch(batch["id"])
```

```sh
video-studio creative remote elements --library-id departures
video-studio creative remote estimate render-request.json
video-studio creative remote batch batch-request.json --idempotency-key departure-cards-1
video-studio creative remote status "$BATCH_ID"
```

Use `creative remote element` to fetch an exact revision and `render` to submit
a single render. Use `batches` to list receipts or `cancel` with a batch ID to
stop unfinished jobs. The CLI prints JSON.

The TypeScript client in `web/lib/creativeRender.ts` accepts an authenticated
request function. In the Studio web app, pass its server-side `api` function.

```ts
import { api } from "./api";
import { creativeRenderClient, type CreativeBatchRequest } from "./creativeRender";

export async function queueDepartureCards(body: CreativeBatchRequest) {
  const studio = creativeRenderClient(api);
  return studio.submitBatch(body, "departure-cards-1");
}
```

### Pixel magnifier

Publish a magnifier with `POST /v1/creative/elements`. Set the layer kind to `pixel_magnifier_v1`. Bind its `asset_id` to a rights-attested workspace image and set `asset_sha256` to the digest of the original PNG or JPEG. The required `origin` is the top-left pixel of an 8×8 crop after image orientation is applied. The required `focus` is a zero-based column and row within that crop (0 through 7). The crop must fit. Transparent PNG pixels show the dark recipe background (RGB 20, 24, 30). Partly transparent pixels blend with that background. A composition supports one magnifier whose pixel area fits the canvas budget.

Use this layer with a 640×360 composition at 24 fps and 36 frames. Replace the digest with the workspace image digest before computing the design reference.

```json
{"kind":"pixel_magnifier_v1","id":"detail","width":640,"height":360,"end_frame":36,"asset_id":"source","asset_sha256":"0000000000000000000000000000000000000000000000000000000000000000","origin":[0,0],"focus":[5,2]}
```

List the saved revision with `GET /v1/creative/elements`. Submit its `library_id` and complete `reference` to `POST /v1/creative/renders` with `format: "mp4"` and an `Idempotency-Key`. The first frame fits the entire crop. The camera reaches 4× magnification at one second and holds on the focus pixel. The same clock supports stills and both orientations.

### `POST /v1/studio/projects/{project_id}/compositions/{composition_id}/render`

`POST /v1/studio/projects/{project_id}/compositions/{composition_id}/render` queues a private MP4 from a saved named cut. Use its full composition UUID and an optional `Idempotency-Key`. The job uses the saved canvas, scene order and mute settings and up to 64 ordered clip references to retained local videos, including repeats. The total duration must fit four minutes and the workspace export limit. Distinct source bytes must fit the shared staging budget. Poll the returned job and use its signed `output.mp4` link from `GET /v1/jobs/{id}/files`.

### `GET /v1/tools`

List all registered single-purpose media tools (`video-trim`, `clip-merge`, `speed-ramp`, `frame-extract`, `extract-audio`, `audio-separate`, `color-correct`, `video-diff`, and any additional tools registered in `video_studio.tools.registry`). Optional query: `category` (`video`, `audio`, or `image`). Returns an array of tool descriptors with `inputs`, `params_schema`, `license`, `needs_consent`, `needs_rights`, and `available`. Distinct from the conversational LLM agent catalog (`src/video_studio/agent/tools.py`, `/v1/agent/tools`); see [docs/TOOLS.md](TOOLS.md).

### `GET /v1/tools/{name}`

Return the descriptor and parameter JSON Schema for one registered media tool. Returns `404` when `name` is unknown.

### `POST /v1/tools/{name}/runs`

Validate inputs and parameters and queue an asynchronous `tool_run` job on the worker through `video_studio.studio.jobs.RUNNERS` (`202 Accepted`, returns `JobOut`). Enforces tenant isolation, plan concurrency and render quotas, SSRF validation on `https://` input URLs, optional `Idempotency-Key` replay, and consent/rights attestation when required by the tool. Body: `{"inputs": {"video": "<upload-uuid|asset-name|https-url>"}, "params": {...}}`. Poll `GET /v1/jobs/{id}` and download outputs via `GET /v1/jobs/{id}/files`; compatible video/audio/image outputs are also persisted as tenant upload assets listed in `result.assets`.

### `GET /v1/tools/runs/{job_id}/files/{filename}`

Download one output file written by a succeeded `tool_run` job for the authenticated tenant (`Authorization: Bearer <api-key>`). For unauthenticated signed download links, fetch `GET /v1/jobs/{job_id}/files`, which returns signed `/v1/media/{token}` URLs issued by `storage.sign(..., kind="tool_run")`. Returns `404` for unknown or cross-tenant jobs and files.

## Style bibles and no-voiceover animated films

Manage per-tenant versioned style bibles backed by `ChannelProfile` / `ChannelProfileVersion`, browse 23 built-in animation styles, run side-by-side style tests, and drive the approval-gated animated film and shot reference-frame gate workflow. See [docs/FILM_WORKFLOW.md](FILM_WORKFLOW.md).

### `POST /v1/style-bibles`

Create a per-tenant versioned style bible (`201 Created`), optionally seeded from a built-in animation `style_id` and activated immediately via `activate: true`.

### `GET /v1/style-bibles`

List all style bibles owned by the authenticated tenant with their current versions and active status.

### `GET /v1/style-bibles/active`

Return the tenant's currently active style bible, or `404` when none is active.

### `GET /v1/style-bibles/{bible_ref}`

Read one style bible by UUID or name. Pass optional `?version=<n>` to inspect a historical revision. Cross-tenant or unknown references return `404`.

### `PATCH /v1/style-bibles/{bible_ref}`

Update a style bible's name or config fields (incrementing its version and retaining prior revisions), or adapt it to a target animation style via `rewrite_for_style`.

### `POST /v1/style-bibles/{bible_ref}/use`

Mark the referenced style bible active for the authenticated tenant so subsequent director and film runs inherit its rules.

### `DELETE /v1/style-bibles/{bible_ref}`

Delete a style bible owned by the authenticated tenant. Returns `404` for unknown or cross-tenant references.

### `GET /v1/films/styles`

Return the catalog of 23 built-in animation styles with descriptions, palettes, and render hints.

### `POST /v1/films/style-test`

Queue an asynchronous `film_style_test` job (`202 Accepted`, returns `JobOut`) rendering the same short test sequence across multiple requested animation styles side by side.

### `POST /v1/films/ideas`

Queue an asynchronous `film_ideas` job (`202 Accepted`, returns `JobOut`) generating no-voiceover animated film ideas from a topic hint, active style bible, and/or optional base64 reference screenshot.

### `GET /v1/films`

List DB-backed film manifests owned by the authenticated tenant, newest first (optional `limit`, 1–100).

### `POST /v1/films/plan`

Create a film manifest and queue an asynchronous `film_plan` job (`202 Accepted`) producing a structured scene list in `awaiting_approval` status.

### `GET /v1/films/{film_id}`

Read one film manifest, including status, revision number, scene plan, job IDs, rendered artifacts, titles, and shot-gate state. Cross-tenant IDs return `404`.

### `POST /v1/films/{film_id}/approve`

Approve a film in `awaiting_approval` status so rendering may proceed.

### `POST /v1/films/{film_id}/revise`

Apply plain-English revision notes to a film's scene plan, incrementing its revision and returning it to `awaiting_approval`.

### `POST /v1/films/{film_id}/render`

Queue an asynchronous `film_render` job (`202 Accepted`) for an approved film. Enforces the shot reference-frame gate by default unless `skip_frame_gate: true` is passed.

### `POST /v1/films/{film_id}/fix`

Queue an asynchronous `film_fix` job (`202 Accepted`) applying plain-English fix notes to a film and optionally re-rendering it.

### `POST /v1/films/{film_id}/export`

Queue an asynchronous `film_export` job (`202 Accepted`) writing the final mastered MP4 and manifest for a rendered film.

### `POST /v1/films/{film_id}/thumbnails`

Queue an asynchronous `film_thumbnails` job (`202 Accepted`) generating three 1280x720 thumbnails matching the film's style with short overlay copy.

### `POST /v1/films/{film_id}/titles`

Queue an asynchronous `film_titles` job (`202 Accepted`) generating five title options for the film.

### `POST /v1/films/shots/preview`

Queue an asynchronous `film_shot_preview` job (`202 Accepted`) rendering a full-resolution reference test frame for a shot before committing to a full render.

### `GET /v1/films/shots/{gate_id}`

Inspect one shot reference-frame gate's status, approval notes, and preview metadata.

### `GET /v1/films/shots/{gate_id}/frame`

Download the rendered reference preview PNG for a shot gate (tenant-isolated).

### `POST /v1/films/shots/{gate_id}/approve`

Approve a shot reference-frame gate so the full shot or film render may proceed.

### `POST /v1/films/shots/{gate_id}/reject`

Reject a shot reference-frame gate with optional feedback notes.

### `POST /v1/films/shots/{gate_id}/render`

Queue an asynchronous `film_shot_render` job (`202 Accepted`, returns `JobOut`) to render the full shot MP4 from an approved gate (or with `skip_frame_gate: true`).

## Localization, glossaries, subtitles, and dubbing

Translate captions into 26 languages (Latin, Cyrillic, Greek, CJK, RTL), manage tenant/channel terminology glossaries, validate/export/optimize subtitles against Netflix-style quality rules, and dub videos into target languages.

### `GET /v1/localize/languages`

List all supported localization, subtitle, and dubbing languages with script, text direction, and bundled font metadata.

### `GET /v1/glossaries`

Read the tenant's terminology glossary, or a specific channel's glossary via `?channel_id=<uuid>` (merging tenant default terms unless `include_default=false`).

### `PUT /v1/glossaries`

Replace the full tenant or channel terminology glossary with a supplied list of `{src, tgt, note?}` entries.

### `POST /v1/glossaries/terms`

Add or update (`201 Created`) one or more `{src, tgt, note?}` terminology entries in the tenant or channel glossary.

### `DELETE /v1/glossaries/terms/{src}`

Remove a single source term from the tenant or channel (`?channel_id=<uuid>`) glossary.

### `POST /v1/subtitles/validate`

Validate raw SRT/VTT content or structured cues against Netflix-style rules (line length, line count, cue duration, CPS reading speed, orphan words, overlaps).

### `POST /v1/jobs/{job_id}/subtitles/validate`

Validate a succeeded job's subtitles against Netflix-style quality rules, with optional language and threshold overrides.

### `GET /v1/jobs/{job_id}/subtitles`

Export a succeeded job's subtitles in `srt`, `vtt`, or `ass` format (`?format=...&reflow=true|false&max_chars_per_line=...`) together with a quality validation report.

### `POST /v1/jobs/{job_id}/subtitles/optimize`

Optimize a succeeded job's subtitles via sentence/meaning splitting and balanced 2-line reflow, returning formatted output (`srt`, `vtt`, or `ass`) and a validation report.

### `POST /v1/jobs/{job_id}/dub`

Queue an asynchronous dubbed child job (`202 Accepted`, returns `JobOut`) that synthesizes target-language TTS, fits segment timings, preserves background audio (`auto`, `demucs`, `duck`, or `off`), and muxes a dubbed MP4 plus isolated `dub_track.wav`. Enabling `voice_match: true` requires an explicit `consent_attestation`.

## Declarative timeline renders

Agents can submit a versioned, multi-track declarative render specification (`schema_version: "1"`) describing `video`, `image`, `audio`, `caption`, `text`, and `motion` tracks with `start_ms`, `in_ms`, and `out_ms` trim points, FFmpeg `xfade` transitions, and output settings (`width`, `height`, `fps`, `format`). Specs adapt `video_studio.timeline.Timeline` and `video_studio.graphics.creative_spec.CreativeSpec` and render deterministically (`-fflags +bitexact`, fixed seeds). Full contract: [docs/RENDER_SPEC.md](RENDER_SPEC.md).

### `GET /v1/schemas/render-spec/1`

Return the published JSON Schema (Draft 2020-12) for declarative render spec version `"1"`.

Parameters: `Authorization` header.
Responses: `200` — JSON Schema object; `401` — missing or invalid key.

### `POST /v1/renders/validate`

Validate a declarative render specification without queuing a job or spending quota. Collects every structural, semantic, motion-spec, tenant upload/asset, and plan-limit error in one pass and reports each with an RFC 6901 JSON pointer (`{"valid": bool, "schema_version": "1", "errors": [{"pointer", "code", "message"}], "warnings": [...], "summary": {...}}`).

Parameters: `Authorization` header; JSON body (`RenderSpec`).
Responses: `200` — `ValidationResult`; `413` — body exceeds 256 KiB; `422` — malformed JSON.

### `POST /v1/renders/estimate`

Compute output `duration_ms`, `frame_count`, tenant `quota` impact (from live usage and plan limits), and `provider_cost_usd` dynamically from the spec and server pricing settings. When any clip references a provider whose unit pricing is not configured on the server, `provider_cost_usd` is `null` and `provider_cost_reason` explains why.

Parameters: `Authorization` header; JSON body (`RenderSpec`).
Responses: `200` — `RenderEstimateOut`; `413` — body exceeds 256 KiB; `422` — invalid render spec (errors include RFC 6901 JSON pointers).

### `POST /v1/renders`

Validate a declarative render specification and enqueue a deterministic FFmpeg render job (`kind: "timeline_render"`). Send an optional `Idempotency-Key` header (1–128 printable ASCII characters) so retries return the original job instead of double-enqueueing; reusing a key with a different spec returns `409`. Missing or cross-tenant uploads/assets answer `404`; pinned digest mismatches answer `409`; quota or concurrency limits answer `429` with `Retry-After`.

Parameters: `Authorization` header; optional `Idempotency-Key` header; JSON body (`RenderSpec`).
Responses: `202` — `RenderJobOut`; `404` — referenced upload or asset not found; `409` — digest or idempotency conflict; `413` — body exceeds 256 KiB; `422` — validation errors with JSON pointers; `429` — quota/concurrency/rate limit; `503` — storage unavailable.

### `GET /v1/renders/{render_id}`

Fetch status, progress, output metadata, result, and (once succeeded) signed download `files` URLs for a declarative render job owned by the authenticated tenant. Pass `?wait_s=0..30` to long-poll until terminal state.

Parameters: `Authorization` header; path `render_id` (UUID); optional query `wait_s` (0–30).
Responses: `200` — `RenderJobOut`; `404` — render job not found or belongs to another tenant.

### `GET /v1/renders/{render_id}/frame`

Return a single-frame preview PNG (`image/png`) at timestamp `t` seconds (`?t=0.0`, default `0.0`). For succeeded jobs, extracts the exact frame from the rendered output with `-bitexact`; for queued or running jobs, renders a deterministic preview frame directly from the stored spec.

Parameters: `Authorization` header; path `render_id` (UUID); query `t` (float >= 0, seconds).
Responses: `200` — `image/png` bytes with `X-Frame-Timestamp` header; `404` — render job not found or belongs to another tenant; `409` — render job failed or was cancelled; `410` — render files were purged; `422` — timestamp `t` exceeds render duration.

### `GET /v1/budget/summary`

Aggregate persistent provider spend for the authenticated tenant in a UTC calendar month (and optionally one job),
backed by the shared `agent_ledger` table (`entry_kind="provider"`). Open reservations and unknown (`uncertain`)
outcomes count fail-closed against per-job and per-tenant caps until reconciled.

Query parameters: `month` (`YYYY-MM`, default current UTC month), `job_id` (optional job UUID).
Responses: `200` — `BudgetSummaryOut` (`month`, `job_id`, `tenant_cap_usd`, `settled_usd`, `reserved_usd`,
`uncertain_usd`, `charged_usd`, `remaining_tenant_usd`, counts, and `to_reconcile`); `422` — bad month.

### `GET /v1/budget/reservations`

List persistent provider budget reservations owned by the authenticated tenant, newest first.

Query parameters: `job_id` (UUID), `state` (`reserved`, `settled`, `released`, `uncertain`), `provider`,
`month` (`YYYY-MM`), `limit` (1–200, default 50).
Responses: `200` — array of `BudgetReservationOut`; `422` — invalid filter.

### `GET /v1/budget/reservations/{reservation_id}`

Inspect one provider budget reservation owned by the authenticated tenant, including its `idempotency_key`,
`provider_request_id`, attempt count, reserved/actual/charged USD, and timestamps.

Responses: `200` — `BudgetReservationOut`; `404` — unknown reservation or owned by another tenant.

### `POST /v1/budget/reservations/{reservation_id}/reconcile`

Reconcile an `uncertain` or stale `reserved` provider reservation owned by the authenticated tenant so unknown
outcomes never remain stuck or get billed twice.

Body (`application/json`): `{"actual_usd": 0.05, "note": "..."}` to settle at the confirmed provider charge, or
`{"release": true, "note": "..."}` to release as `$0` unbilled. Specify exactly one mode.

Responses: `200` — updated `BudgetReservationOut`; `404` — unknown or another tenant's reservation; `409` — already
settled/released or call may still be running; `422` — invalid body.

## Self-serve authentication and billing

Self-serve signup, email verification, password login/reset, and subscription plan/status endpoints (see [BILLING.md](BILLING.md)).

### `POST /v1/auth/signup`

Create a self-serve user and `pending_payment` workspace without disclosing whether the email already exists (`202 Accepted`). Rate-limited by client IP and email hash.

### `POST /v1/auth/verify-email`

Consume a single-use email verification token atomically (`{"token": "..."}`) and mark the user's email address verified.

### `POST /v1/auth/login`

Authenticate with email and password (`{"email": "...", "password": "...", "mint_api_key": true|false}`), set an `HttpOnly` session cookie, and optionally mint a tenant API key.

### `POST /v1/auth/logout`

Revoke the current browser session (enforcing CSRF checks when a session cookie is present) and clear the session cookie.

### `POST /v1/auth/password-reset/request`

Issue a single-use password reset token and deliver a reset link in the background without revealing whether an account exists.

### `POST /v1/auth/password-reset/confirm`

Consume a single-use password reset token (`{"token": "...", "new_password": "..."}`), update the password hash, and revoke all existing user sessions.

### `GET /v1/auth/me`

Return the currently authenticated workspace, user profile, plan, and `billing_status` (exempt from `402` payment gating).

### `POST /v1/auth/magic-link/request`

Request a single-use passwordless magic sign-in link (`{"email": "..."}`). Always returns `202 Accepted` with a generic
response to prevent account enumeration; IP and email rate-limited.

### `POST /v1/auth/magic-link/verify`

Consume a single-use magic sign-in token atomically (`{"token": "..."}`, optional `mint_api_key`), set an `HttpOnly`
`vs_session` cookie, and return account + entitlement status. Returns `400` on invalid, expired, or replayed tokens.

### `POST /v1/auth/welcome/exchange`

Server-verify a completed Polar `checkout_id` (`{"checkout_id": "..."}`) with Polar's Checkouts API, provision or
activate the tenant and passwordless owner user, set an `HttpOnly` `vs_session` cookie for instant access, and queue a
magic sign-in link email via Resend. Returns `402` if payment is still open, `404` if checkout is missing or belongs to
another tenant.

### `GET /v1/billing/plans`

Return the public catalog of hosted plans (`free`, `creator`, `creator_annual`, `pro`, `pro_annual`, `business`,
`business_annual`), one-time credit top-up packs (`topup_s`, `topup_m`, `topup_l`), and the `self_hosted` commercial
license with quota limits, AI credit entitlements, active payments provider (`polar` or `stripe`), and live cached
Polar display prices (never hard-coded; no authentication required). Optional query filters: `kind`
(`subscription` | `topup` | `license`) and `interval` (`month` | `year` | `one_time`).

### `GET /v1/billing/usage`

Return the authenticated workspace's billing usage summary (exempt from `402` payment gating): render seconds used vs
plan + active top-up bonus render seconds, AI credits used vs plan allowance + unexpired top-up credit balance, per-source
spend breakdown (`provider`, `agent`, `studio`), upgrade/top-up URLs, and recent `billing_credit_ledger` entries.
Optional query params: `month` (`YYYY-MM`, UTC) and `ledger_limit` (`1`–`100`, default `20`).

### `GET /v1/billing/status`

Return the authenticated workspace's plan, `billing_status`, active entitlement flag, top-up credit balances, and pricing/upgrade URLs (exempt from `402` payment gating).

## Ingest transforms, Serve asset registry, and tenant destinations

Transcode uploaded or public-HTTPS sources into durable normalized renditions, inspect hosted assets with retention policies, and deliver finished renders to tenant-owned external destinations (see [DESTINATIONS.md](DESTINATIONS.md)).

### `POST /v1/ingest/transforms`

Transcode a tenant-owned ready `upload_id` or a public HTTPS `url` (guarded by `netguard.py` SSRF checks and redirect re-checking) into one or more normalized renditions (`cfr_proxy`, `extract_audio`, `thumbnail`, `contact_sheet`), registering each produced file in the durable Serve asset registry.

Responses: `201` — `IngestTransformOut` (`source` summary + `assets[]`); `404` — unknown or cross-tenant `upload_id`; `422` — SSRF violation (non-HTTPS, private/loopback IP, malicious redirect) or invalid transform options.

### `GET /v1/serve/assets`

List durable hosted Serve assets belonging to the authenticated tenant, newest first. Query parameters: `kind`, `job_id`, `include_expired` (default `false`), `limit` (1–200, default 50).

Responses: `200` — array of `ServeAssetOut`.

### `GET /v1/serve/assets/{asset_id}`

Inspect one durable Serve asset owned by the authenticated tenant (dimensions, codecs, fps, duration, bytes, SHA-256, `signed_url`, optional `cdn_url`, `retention_ttl_s`, `expires_at`).

Responses: `200` — `ServeAssetOut`; `404` — unknown, deleted, or cross-tenant asset.

### `DELETE /v1/serve/assets/{asset_id}`

Delete one tenant-owned durable Serve asset and its stored bytes.

Responses: `204`; `404` — unknown, deleted, or cross-tenant asset.

### `GET /v1/serve/renders/{render_id}`

Look up all durable Serve assets and destination delivery receipts for a tenant-owned render job (auto-registering finished render outputs on first lookup).

Responses: `200` — `ServeRenderOut`; `404` — unknown or cross-tenant render job.

### `GET /v1/serve/media/{token}`

Stream a durable Serve asset file authorized by its HMAC-signed token (no API key required).

Responses: `200` — media bytes; `403` — invalid or expired token; `404` — file not found.

### `POST /v1/destinations`

Create a tenant-owned encrypted delivery destination (`s3`, `r2`, `gcs`, `azure_blob`, `mux`, `vimeo`, `http_push`). Credentials are sealed at rest with `tenant_secrets.py` (never returned or logged); all destination URLs are checked via `netguard.py`.

Responses: `201` — `DestinationOut`; `409` — duplicate destination name; `422` — SSRF violation or invalid config/credentials.

### `GET /v1/destinations`

List this tenant's configured delivery destinations with redacted credentials. Query parameters: `kind`, `limit` (1–200, default 50).

Responses: `200` — array of `DestinationOut`.

### `GET /v1/destinations/{destination_id}`

Inspect one tenant-owned delivery destination (credentials are never returned).

Responses: `200` — `DestinationOut`; `404` — unknown or cross-tenant destination.

### `PATCH /v1/destinations/{destination_id}`

Update a tenant-owned delivery destination's `name`, `config`, `enabled` flag, or rotate encrypted `credentials`.

Responses: `200` — `DestinationOut`; `404` — unknown or cross-tenant destination; `409` — duplicate name; `422` — SSRF violation or invalid config/credentials.

### `DELETE /v1/destinations/{destination_id}`

Soft-delete a tenant-owned delivery destination.

Responses: `204`; `404` — unknown or cross-tenant destination.

### `GET /v1/destinations/{destination_id}/deliveries`

List durable delivery receipts for one tenant-owned destination, newest first. Query parameters: `job_id`, `limit` (1–200, default 50).

Responses: `200` — array of `DestinationDeliveryOut`; `404` — unknown or cross-tenant destination.

### `GET /v1/destinations/deliveries/{delivery_id}`

Inspect one durable destination delivery receipt owned by the authenticated tenant.

Responses: `200` — `DestinationDeliveryOut`; `404` — unknown or cross-tenant delivery.

### `POST /v1/destinations/deliveries/{delivery_id}/retry`

Trigger an immediate delivery retry for a `pending` or `failed` destination delivery.

Responses: `200` — updated `DestinationDeliveryOut`; `404` — unknown or cross-tenant delivery; `409` — delivery already succeeded; `410` — source render file no longer on disk.

## Parameterized render templates

### `POST /v1/render-templates`

Create a tenant-scoped parameterized `RenderSpec` template with typed `{{merge}}` variables (`201 Created`, `409` on duplicate name, `422` on invalid blueprint or undeclared placeholders). See [RENDER_TEMPLATES.md](RENDER_TEMPLATES.md).

### `GET /v1/render-templates`

List this tenant's parameterized render templates, newest first (`?limit=50&offset=0`).

### `GET /v1/render-templates/{template_id}`

Fetch one parameterized render template owned by this tenant (`404` for unknown or cross-tenant IDs).

### `PATCH /v1/render-templates/{template_id}`

Update a render template's metadata, blueprint, or typed variable declarations and increment its `version` (`404` cross-tenant, `409` duplicate name).

### `DELETE /v1/render-templates/{template_id}`

Delete an owned render template (`204 No Content`, `404` cross-tenant). Previously created render jobs remain intact.

### `POST /v1/render-templates/{template_id}/preview`

Dry-run typed `{{merge}}` variable substitution and validate the resulting `RenderSpec` without queuing a render job.

### `POST /v1/render-templates/{template_id}/render`

Merge typed `{{merge}}` variables into an owned template and enqueue one deterministic `timeline_render` job (`202 Accepted`; supports `Idempotency-Key`, `409` on key mismatch, `404` cross-tenant).

### `POST /v1/render-templates/{template_id}/batch`

Stamp JSON `rows[]` or `csv` text (1–100 rows) through an owned render template and enqueue one `timeline_render` job per valid row (`202 Accepted`; supports `Idempotency-Key`, `409` on key mismatch, `429` when batch exceeds quota, `404` cross-tenant).

## Illustrated explainer (VS-15-002)

Tenant-scoped 16:9 (1920x1080) hand-drawn illustrated-explainer planning, validation, character consistency check, contact-sheet preview, and per-shot cached rendering. CLI: `video-studio illustrated`. See [docs/illustrate.md](illustrate.md).

### `GET /v1/illustrated/styles`

List available illustrated-explainer style profiles, shot kinds, and camera moves.

### `GET /v1/illustrated/styles/{style_id}`

Inspect one built-in illustrated-explainer style profile (`404` if unknown).

### `POST /v1/illustrated/plan`

Plan 16:9 illustrated-explainer beats from episode chapters and a VS-15-001 `ReferenceProfile`.

### `POST /v1/illustrated/validate`

Validate an illustrated-explainer plan against sentence coverage, cue words, shot length bounds, and character lock.

### `POST /v1/illustrated/character-check`

Run structural SVG character-sheet lock and calibrated cross-beat vision consistency checks.

### `POST /v1/illustrated/contact-sheet`

Render a labeled mid-frame contact sheet preview before committing to a full render.

### `POST /v1/illustrated/render`

Render an illustrated-explainer episode with per-shot immutable caching, vision QA, and ffprobe verification (supports `Idempotency-Key`).

### `GET /v1/illustrated/episodes`

List this tenant's rendered illustrated-explainer episodes.

### `GET /v1/illustrated/episodes/{episode_id}`

Fetch one tenant-owned illustrated-explainer episode (`404` for unknown or cross-tenant IDs).

## Audio polish

### `GET /v1/audio-polish/capabilities`

Report available audio polish engines on this server: FFmpeg/FFprobe availability, EBU R128 loudnorm defaults (`-14.0 LUFS`, `±1.0 LU`, `-1.5 dBTP`), waveform overlay options, and process-isolated speech denoise backends (`rnnoise` BSD-3-Clause, `deepfilternet` MIT/Apache-2.0, `fft` LGPL, `nlmeans` LGPL).

Responses: `200` — capabilities JSON object; `401` — unauthorized.

### `POST /v1/audio-polish/measure`

Measure EBU R128 integrated loudness (`input_i_lufs`, `input_true_peak_dbtp`, `input_lra_lu`, `is_silent`, `within_tolerance`) on a tenant-owned ready upload (`upload_id`) or succeeded job (`job_id`) in a bounded CPU slot.

Responses: `200` — loudness measurement; `404` — unknown or cross-tenant upload/job; `409` — upload not ready or job not succeeded; `422` — validation error or unreadable media; `429` — CPU concurrency limit reached.

### `POST /v1/audio-polish/normalize`

Queue two-pass EBU R128 loudness normalization (default `-14.0 LUFS ± 1.0 LU`, `-1.5 dBTP`) on a tenant-owned ready upload (`upload_id`) or succeeded job (`job_id`). Produces normalized media (`output.wav` / `output.mp4` / `output.m4a`) and `verify.json` containing the FFmpeg `loudnorm` measurement. Supports `Idempotency-Key`.

Responses: `202` — `JobOut`; `404` — unknown or cross-tenant upload/job; `409` — upload not ready, job not succeeded, or idempotency conflict; `422` — validation error.

### `POST /v1/audio-polish/denoise`

Queue process-isolated speech noise removal (`backend`: `auto`, `rnnoise` BSD-3-Clause via FFmpeg `arnndn`, `deepfilternet` MIT/Apache-2.0 via isolated `deepFilter`/`python -I`, `fft` via `afftdn`, or `nlmeans` via `anlmdn`) with optional post-denoise `-14 LUFS` normalization (`normalize: true`) and `verify.json`. Supports `Idempotency-Key`.

Responses: `202` — `JobOut`; `404` — unknown or cross-tenant upload/job; `409` — not ready/succeeded or idempotency conflict; `422` — validation error; `503` — explicitly requested backend unavailable on this server.

### `POST /v1/audio-polish/waveform`

Queue an audio-led H.264/AAC MP4 render (default `1080x1920@30fps`) from a tenant-owned audio upload (`upload_id`), with optional `waveform_enabled` (`showwaves` overlay over solid `background_hex` or tenant-owned image/video `background_upload_id`), optional process-isolated denoise, and `-14 LUFS` loudness normalization recorded in `verify.json`. Supports `Idempotency-Key`.

Responses: `202` — `JobOut`; `404` — unknown or cross-tenant audio/background upload; `409` — upload not ready or idempotency conflict; `422` — validation error (hex color, odd dimensions, waveform larger than frame); `503` — requested denoise backend unavailable.

### `GET /v1/audio-polish/jobs/{job_id}/verify`

Return the parsed `verify.json` (including FFmpeg `loudnorm` telemetry) for a tenant-owned succeeded job.

Responses: `200` — `verify.json` object; `404` — unknown, purged, missing `verify.json`, or cross-tenant job; `409` — job has not succeeded.

### `GET /v1/audio-polish/jobs/{job_id}/files/{filename}`

Download a produced output artifact (`output.mp4`, `output.wav`, `output.m4a`, or `verify.json`) from a tenant-owned succeeded audio-polish job.

Responses: `200` — binary/JSON file; `404` — unknown file, traversal path, unknown/purged job, or cross-tenant job; `409` — job has not succeeded.

## Face-tracking auto-reframe

### `GET /v1/reframe/status`

Report availability of FFmpeg, FFprobe, MediaPipe (Apache-2.0), and the built-in active-speaker face detector, plus default output dimensions (`1080x1920`) and frame rate (`30` fps).

Responses: `200` — status JSON object; `401` — missing or invalid API key.

### `POST /v1/reframe`

Queue an asynchronous `auto_reframe` job (`202 Accepted`, `JobOut`) that crops a landscape source to `9:16` (`1080x1920@30fps` by default) following the active speaker's face with smoothed horizontal pan and automatic center-crop fallback when no face is found. Supply exactly one of `source_upload_id` (ready tenant-owned video upload) or `source_job_id` (succeeded tenant-owned job with an MP4 output). Optional fields: `detector` (`auto`, `mediapipe`, `builtin`), `output_width`, `output_height`, `fps`, `sample_fps`, `min_face_ratio`, `min_hold_s`, `max_pan_px_per_sec`, `deadband_px`, `smoothing_alpha`. Supports `Idempotency-Key` (`409` on mismatch).

Responses: `202` — `JobOut`; `404` — unknown or cross-tenant upload/job; `409` — source not ready/succeeded or idempotency conflict; `422` — invalid parameters or non-video source; `429` — quota/rate limit; `503` — storage unavailable or `detector="mediapipe"` requested when MediaPipe is not installed.

### `GET /v1/reframe`

List this tenant's `auto_reframe` jobs, newest first. Query parameters: `limit` (1–100, default 20), `before` (optional UTC ISO 8601 cursor).

Responses: `200` — array of `JobOut`.

### `GET /v1/reframe/{job_id}`

Fetch one tenant-owned `auto_reframe` job, including its `reframe` telemetry, recorded `verify.json` payload, and signed download links (`output.mp4`, `verify.json`) once succeeded. Optional query `wait_s` (0–30) long-polls until terminal.

Responses: `200` — `ReframeJobOut`; `404` — unknown, non-reframe, purged, or cross-tenant job.

### `GET /v1/reframe/{job_id}/verify`

Return the `verify.json` telemetry for a succeeded tenant-owned `auto_reframe` job, including `reframe.mode` (`face_tracked` or `center_fallback`), `reframe.fallback_center_crop`, `reframe.fallback_reason`, `reframe.detector`, and `reframe.speaker_in_frame_ratio`.

Responses: `200` — JSON object; `404` — unknown or cross-tenant job, or missing `verify.json`; `409` — job has not succeeded.

### `GET /v1/reframe/{job_id}/files/{filename}`

Download `output.mp4` or `verify.json` from a succeeded tenant-owned `auto_reframe` job.

Responses: `200` — file stream; `404` — unknown/cross-tenant job or disallowed/missing filename; `409` — job has not succeeded.

## Transcript cuts and configurable filler removal

### `GET /v1/transcript-cuts/fillers`

List built-in single-word and multi-word filler lexicons per supported language (`en`, `es`, `fr`, `de`, `pt`, `it`, `ja`). Optional query `language` (ISO/BCP-47 tag, e.g. `es-MX`) filters to one language (`404` if unsupported).

### `GET /v1/jobs/{job_id}/transcript`

Dashboard transcript view for a succeeded uploaded-video or transcript-cut job: returns `job_id`, `source_job_id`, `source_upload_id`, `language`, `before_duration_ms`, `after_duration_ms`, `removed_duration_ms`, `fps`, indexed source `words` (each with `index`, `text`, `start_ms`, `end_ms`, `kept`, `removed_reason`, `speaker`), `output_words`, `turns`, `cut_list`, and `captions`. Returns `404` for unknown or cross-tenant jobs, `409` for unfinished or non-transcript jobs, `410` if files were purged.

### `POST /v1/jobs/{job_id}/transcript/cuts/preview`

Dry-run filler removal, retake removal, silence shortening, and explicit word/span deletion (`deleted_word_indices`, `deleted_time_ranges_ms`, `remove_fillers`, `filler_words`, `replace_default_fillers`, `filler_language`, `remove_retakes`, `remove_silences`, `fps`) against an owned succeeded job's word transcript without creating a job or charging quota. Returns `200` with planned `before_duration_ms`, `after_duration_ms`, `removed_duration_ms`, `max_boundary_drift_ms`, `cut_list`, `kept_words`, and synced `captions`; `404` cross-tenant; `409` unfinished/non-transcript; `422` invalid indices or deleting every word.

### `POST /v1/jobs/{job_id}/transcript/cuts`

Delete transcript words, time spans, per-language fillers, retakes, or silences from a succeeded uploaded-video job and enqueue a frame-synced `transcript_cut` child job (`source_job_id` = parent job ID, `source_upload_id` = parent upload ID). Renders `output.mp4` (`1080x1920`, H.264 + 48 kHz AAC) with captions and audio kept in sync within one frame at every cut, and writes `before_duration_ms`, `after_duration_ms`, `removed_duration_ms`, and `cut_list` into `timeline.json`. Responses: `202 Accepted` (`JobOut`), `404` cross-tenant, `409` unfinished job or missing source upload, `422` invalid indices/ranges or exceeding plan duration cap, `429` over quota/concurrency.

## Brand kits

Tenant-scoped brand kits (`VS-08-007`) store validated RGBA logo watermarks (position, opacity, scale, margin), caption color palettes and typography overrides, custom `.ttf`/`.otf` fonts, and 0.5–15 s intro/outro video bumpers. Pass a kit's `id` as `brand_kit_id` or `brand_kit` (or `"default"` for the tenant's default kit) to `POST /v1/jobs` to apply the logo, colors/font, and intro/outro automatically during rendering. Another tenant's kit id returns `404` on every route.

### `POST /v1/brand-kits`

Create a tenant-scoped brand kit (`name`, optional `slug`, `is_default`, optional `colors`: `primary_text_color`, `stroke_color`, `box_color`, `highlight_color`, `font_size`, `stroke_width`, `y_ratio`). Marking `is_default: true` demotes any previous default kit for this tenant.

Responses: `201` — `BrandKitOut`; `422` — invalid color hex, typography range, or unknown keys.

### `GET /v1/brand-kits`

List this tenant's active brand kits, default kit first.

Responses: `200` — array of `BrandKitOut`.

### `GET /v1/brand-kits/default`

Fetch this tenant's current default brand kit.

Responses: `200` — `BrandKitOut`; `404` — no default brand kit is set for this tenant.

### `GET /v1/brand-kits/{kit_id}`

Fetch one tenant-owned brand kit by UUID.

Responses: `200` — `BrandKitOut`; `404` — unknown, malformed, deleted, or cross-tenant kit id.

### `PATCH /v1/brand-kits/{kit_id}`

Update a brand kit's `name`, `slug`, `is_default`, caption `colors`, stored logo placement (`logo_position`, `logo_opacity`, `logo_scale_width_ratio`, `logo_margin_px`), or remove stored media (`clear_logo`, `clear_font`, `clear_intro`, `clear_outro`).

Responses: `200` — updated `BrandKitOut`; `404` — unknown or cross-tenant kit id; `422` — invalid colors/placement or logo placement update before a logo is uploaded.

### `DELETE /v1/brand-kits/{kit_id}`

Soft-delete a tenant-owned brand kit and unlink its stored media files.

Responses: `200` — `{"deleted": "<kit_id>"}`; `404` — unknown or cross-tenant kit id.

### `PUT /v1/brand-kits/{kit_id}/logo`

Upload or replace a brand kit's RGBA logo watermark (raw PNG, WebP, or JPEG bytes as the request body; up to 25 MiB, <= 4096 px, <= 25 MP). Query parameters: `filename`, `position` (`top-left`, `top-right`, `bottom-left`, `bottom-right`, `top-center`), `opacity` (`0.05..1.0`), `scale_width_ratio` (`0.05..0.40`), `margin_px` (`0..240`).

Responses: `200` — updated `BrandKitOut`; `404` — unknown or cross-tenant kit id; `413` — exceeds 25 MiB; `422` — corrupt/unsupported image or invalid placement.

### `PUT /v1/brand-kits/{kit_id}/font`

Upload or replace a brand kit's custom caption font (raw `.ttf` or `.otf` bytes as the request body; up to 25 MiB, verified in an isolated subprocess). Query parameter: `filename`.

Responses: `200` — updated `BrandKitOut`; `404` — unknown or cross-tenant kit id; `413` — exceeds 25 MiB; `422` — invalid or unsupported font file.

### `PUT /v1/brand-kits/{kit_id}/intro`

Upload or replace a brand kit's intro bumper video clip (raw MP4, MOV, WebM, or MKV bytes as the request body; 0.5–15 s, up to 250 MiB, verified via process-isolated `ffprobe`). Query parameter: `filename`.

Responses: `200` — updated `BrandKitOut`; `404` — unknown or cross-tenant kit id; `413` — exceeds 250 MiB; `422` — unsupported codec/container or out-of-range duration.

### `PUT /v1/brand-kits/{kit_id}/outro`

Upload or replace a brand kit's outro bumper video clip (raw MP4, MOV, WebM, or MKV bytes as the request body; 0.5–15 s, up to 250 MiB, verified via process-isolated `ffprobe`). Query parameter: `filename`.

Responses: `200` — updated `BrandKitOut`; `404` — unknown or cross-tenant kit id; `413` — exceeds 250 MiB; `422` — unsupported codec/container or out-of-range duration.

### `PUT /v1/brand-kits/{kit_id}/watermark`

Upload or replace a brand kit's RGBA watermark overlay (raw PNG, WebP, or JPEG bytes as the request body; up to 25 MiB, <= 4096 px, <= 25 MP). Query parameters: `filename`, `position` (`top-left`, `top-right`, `bottom-left`, `bottom-right`, `top-center`), `opacity` (`0.05..1.0`), `scale_width_ratio` (`0.05..0.40`), `margin_px` (`0..240`).

Responses: `200` — updated `BrandKitOut`; `404` — unknown or cross-tenant kit id; `413` — exceeds 25 MiB; `422` — corrupt/unsupported image or invalid placement.

### `POST /v1/brand-kits/import-yaml`

Import a brand kit from inline YAML configuration (colors, bundled font names, caption styling, and lower-third defaults) into the authenticated tenant's brand kit store. Local filesystem asset paths in inline HTTP YAML payloads are rejected for SSRF/path-traversal safety; upload binary logos/watermarks separately. Body: `yaml` (required string), optional `name`, `slug`, `is_default`.

Responses: `201` — created `BrandKitOut`; `422` — invalid YAML, unsupported asset path, or validation error.
## Visual style presets & model quality tiers

### `GET /v1/visual-styles`

List all built-in visual style presets (`photorealistic`, `anime`, `watercolor`, `claymation`, `cinematic`, `comic`, `3d-render`, `oil-painting`, `minimalist`, `retro-pixel`), this tenant's custom visual styles (`origin: "tenant"`), and the server's configured fal.ai quality tiers (`standard`, `high`, `ultra`) with mapped models, optional configured unit prices, per-job fal caps, and `allowed_on_plan` computed from the caller's plan. Optional query: `origin=builtin|tenant`.

### `POST /v1/visual-styles`

Create a tenant-owned custom visual style preset (`201 Created`). Body: `slug` (lowercase letters/digits/hyphens; cannot collide with built-in slugs -> `422`; duplicate for this tenant -> `409`), `name`, `prompt_suffix`, optional `description`, `negative_prompt`, and `default_quality_tier` (`standard|high|ultra`).

### `GET /v1/visual-styles/{style_id}`

Inspect one built-in visual style (by slug) or tenant-owned custom visual style (by UUID or slug). Another tenant's custom style returns `404`.

### `PATCH /v1/visual-styles/{style_id}`

Update a tenant-owned custom visual style preset (`name`, `description`, `prompt_suffix`, `negative_prompt`, `default_quality_tier`). Built-in styles return `409`; unknown or cross-tenant styles return `404`.

### `DELETE /v1/visual-styles/{style_id}`

Delete a tenant-owned custom visual style preset (`200` returning the deleted record). Existing jobs retain their copied style prompt snapshot. Built-in styles return `409`; unknown or cross-tenant styles return `404`.
## Auto B-roll for uploaded footage

### `GET /v1/broll/layouts`

List supported B-roll insert layouts and user-facing aliases (`cover`/`full`, `split`/`split_50_50`/`split-50`, `split-35`, `pip`/`pip-br`, `pip-tr`, `rounded`).

Responses: `200` — array of `BrollLayoutOut` (`id`, `aliases`, `description`).

### `POST /v1/broll/plan`

Dry-run B-roll planning over a `ready` uploaded talking-head video (`upload_id`) with a `0–100` `frequency` slider, `default_layout`, optional `layout_cycle` (e.g. `["cover", "split_50_50", "pip"]`), `slot_ms` (1000–4000), optional transcript `words`, and explicit `manual_inserts` (each optionally pinning a tenant-owned `asset_upload_id`). No job is queued and no quota is charged.

Responses: `200` — `BrollPlanOut` (`upload_id`, `duration_ms`, `frequency`, `default_layout`, `insert_count`, `coverage_ms`, `coverage_pct`, `planned[]`); `404` — unknown, deleted, or cross-tenant `upload_id` or `asset_upload_id`; `409` — upload not `ready`; `422` — invalid frequency, unknown layout, non-video upload, or overlapping/out-of-bounds manual windows.

### `POST /v1/broll/jobs`

Queue an uploaded-footage auto/manual B-roll compositing job (`kind: "broll_compose"`, supports `Idempotency-Key`). Resolves each planned insert across explicit tenant uploads (`asset_upload_id`), the tenant B-roll library (`/v1/assets`), stock footage, and optional offline procedural B-roll (`enable_procedural_fallback`), renders a `1080x1920@30fps` H.264 + untouched AAC MP4 with optional burned-in captions, and records every inserted B-roll clip with verified SHA-256 and `Provenance` in `timeline.json` and `broll_manifest.json`.

Responses: `202` — `JobOut`; `404` — unknown, deleted, or cross-tenant `upload_id` or `asset_upload_id`; `409` — upload not `ready` or idempotency key reused with different options; `422` — validation error; `429` — quota or concurrency limit reached.

### `GET /v1/broll/jobs/{job_id}/manifest`

Inspect every B-roll asset inserted into a succeeded tenant-owned job (`broll_compose` or upload captioning job), including timestamps, normalized and requested layouts, SHA-256 digest, and timeline `provenance` (`source`, `license`, `author`, `url`, `upload_id`).

Responses: `200` — `BrollManifestOut`; `404` — unknown job, cross-tenant job, or job without a B-roll manifest; `409` — job has not succeeded yet.

## Team workspaces, roles, invites, server-side sessions, and OIDC SSO

Workspaces support role-based access control (`owner`, `editor`, `viewer`), single-use email invitations, server-side `vs_session` browser sessions (replacing raw API-key cookies), multi-workspace switching, and OIDC SSO for the `business` plan. Another tenant's member, invite, session, or OIDC configuration always returns `404`.

### `GET /v1/team/workspace`

Return a live summary for the authenticated workspace: `tenant_id`, `name`, `plan`, `billing_status`, caller `role`, `member_count`, `pending_invite_count`, `active_session_count`, `oidc_configured`, `oidc_enabled`, and `oidc_slug`.

Responses: `200` — `TeamWorkspaceOut`.

### `GET /v1/team/members`

List all members of the authenticated workspace with their `role` (`owner`, `editor`, `viewer`), email verification state, and display name. Accessible to `owner`, `editor`, and `viewer`.

Responses: `200` — array of `TeamMemberOut`.

### `GET /v1/team/members/{user_id}`

Fetch one workspace member by user UUID (`404` for unknown or cross-tenant users).

Responses: `200` — `TeamMemberOut`; `404` — member not found.

### `PATCH /v1/team/members/{user_id}`

Update a workspace member's `role` (`owner`, `editor`, `viewer`) and/or `display_name`. Requires `owner` role (`403` otherwise). Refuses demoting the workspace's last owner (`409`).

Responses: `200` — `TeamMemberOut`; `403` — not an owner; `404` — unknown or cross-tenant member; `409` — last owner guard; `422` — validation error.

### `DELETE /v1/team/members/{user_id}`

Remove a member from the workspace and immediately revoke all their server-side sessions and user-scoped API keys in this tenant. Requires `owner` role (`403` otherwise). Refuses removing the workspace's last owner (`409`).

Responses: `200` — removed `TeamMemberOut`; `403` — not an owner; `404` — unknown or cross-tenant member; `409` — last owner guard.

### `POST /v1/team/invites`

Create a single-use, expiring email invitation (`email`, `role` defaulting to `"editor"`, `expires_in_hours` 1–336 defaulting to 168) and send the invite link in the background via Resend when configured. Only the SHA-256 hash of `invite_token` (`vsi_...`) is stored; the raw token is returned once in the `201` response. Requires `owner` role.

Responses: `201` — `TeamInviteCreatedOut`; `403` — not an owner; `409` — user already a member or pending invite already exists; `422` — invalid email/role; `429` — pending invite cap or rate limit reached.

### `GET /v1/team/invites`

List invitations for the authenticated workspace (optional `?status=pending|accepted|revoked|expired`). Never exposes raw tokens or token hashes. Requires `owner` role.

Responses: `200` — array of `TeamInviteOut`; `403` — not an owner.

### `GET /v1/team/invites/{invite_id}`

Inspect one invitation owned by the authenticated workspace (`404` for unknown or cross-tenant invites). Requires `owner` role.

Responses: `200` — `TeamInviteOut`; `403` — not an owner; `404` — invite not found.

### `DELETE /v1/team/invites/{invite_id}`

Revoke a pending invitation owned by the authenticated workspace (`409` if already accepted, `404` if unknown or cross-tenant). Requires `owner` role.

Responses: `200` — revoked `TeamInviteOut`; `403` — not an owner; `404` — invite not found; `409` — invite already accepted.

### `POST /v1/auth/invites/accept`

Unauthenticated single-use signed-token endpoint (IP rate-limited). Atomically consumes `token`, creates or attaches the user's `WorkspaceMembership` with the invite's role, sets an `HttpOnly` server-side `vs_session` cookie (clearing any legacy `vs_key` cookie), and optionally mints a role-scoped CLI API key when `mint_api_key: true`. New accounts require `password` (8–128 chars); existing accounts must prove ownership with their password or active session cookie.

Responses: `200` — auth payload with `role` and `session_id`; `400` — invalid, expired, revoked, or already-used invite token; `401` — missing/wrong password for existing account; `422` — missing/invalid password for new account.

### `POST /v1/auth/sessions`

Exchange an authenticated Bearer API key or existing session for a server-side `vs_session` cookie (stored as SHA-256 hash in `user_sessions`), clearing any legacy `vs_key` cookie. Sessions created from an API key are automatically invalidated if that API key is revoked.

Responses: `201` — `AuthSessionOut` (plus `Set-Cookie: vs_session=...`).

### `GET /v1/auth/sessions`

List server-side sessions for the authenticated workspace (optional `?user_id=<uuid>&include_revoked=false`). Owners see all tenant sessions; editors and viewers see only their own sessions. Never returns raw tokens or hashes.

Responses: `200` — array of `AuthSessionOut`.

### `DELETE /v1/auth/sessions/{session_id}`

Revoke one server-side session in the authenticated workspace (`404` for unknown, cross-tenant, or another user's session when called by a non-owner). Clears the `vs_session` cookie if revoking the calling session.

Responses: `200` — revoked `AuthSessionOut`; `404` — session not found.

### `POST /v1/auth/sessions/revoke-all`

Revoke all active server-side sessions for the calling user, or (for `owner` callers) for a specific `user_id` or the entire workspace (`all_tenant: true`). Clears `vs_session` if the calling session was revoked.

Responses: `200` — `{"ok": true, "revoked": <int>}`; `403` — non-owner requesting tenant-wide or another user's revocation.

### `POST /v1/auth/sessions/switch`

Switch an authenticated multi-workspace user to another tenant workspace (`{"tenant_id": "<uuid>"}`) they belong to, rotating the server-side `vs_session` cookie and updating the active `role`. Returns `404` if the user is not a member of the target tenant.

Responses: `200` — auth payload for the target workspace; `400` — non-user API-key caller; `404` — target workspace not found or not a member.

### `GET /v1/auth/workspaces`

List every workspace the authenticated user belongs to with their role and `current: true` on the active workspace.

Responses: `200` — array of `AuthWorkspaceOut`.

### `GET /v1/team/sso/oidc`

Read the authenticated workspace's OIDC SSO configuration (`404` when unconfigured). Never returns `client_secret`; reports `has_client_secret` and `callback_url`. Requires `owner` role.

Responses: `200` — `OidcConfigOut`; `403` — not an owner; `404` — OIDC SSO not configured.

### `PUT /v1/team/sso/oidc`

Create or update the authenticated workspace's OIDC SSO provider configuration. Requires `owner` role and the `business` plan (`403` on `free` or `pro`). Validates `issuer` and optional endpoints as public HTTPS URLs via `netguard`, seals `client_secret` at rest with `tenant_secrets.seal`, and enforces unique `slug`.

Responses: `200` — `OidcConfigOut`; `403` — not an owner or not on the `business` plan; `409` — slug already in use; `422` — invalid URL/SSRF, slug, scopes, or allowed domains.

### `DELETE /v1/team/sso/oidc`

Delete the authenticated workspace's OIDC SSO configuration (`404` if not configured). Requires `owner` role.

Responses: `204`; `403` — not an owner; `404` — OIDC SSO not configured.

### `POST /v1/auth/oidc/{slug}/start`

Public IP-rate-limited route to initiate an OIDC PKCE (`S256`) authorization-code login flow for an enabled `business`-plan workspace. Performs OIDC discovery when endpoints are not explicitly configured, stores a short-lived single-use `OidcAuthState` (`state_hash`, `nonce`, `code_verifier`), and returns `authorization_url`, `state`, and `expires_at`.

Responses: `200` — `OidcStartOut`; `402` — workspace subscription inactive; `403` — workspace not on `business` plan; `404` — unknown or disabled SSO slug; `502` — discovery error.

### `POST /v1/auth/oidc/{slug}/callback`

Public IP-rate-limited route to complete an OIDC PKCE callback (`code`, `state`, optional `mint_api_key`). Atomically consumes `OidcAuthState`, exchanges `code` + `code_verifier` at the IdP's `token_endpoint`, cryptographically verifies the RS256/384/512 or ES256/384/512 `id_token` signature against the IdP's JWKS and validates `iss`, `aud`/`azp`, `exp`, `nonce`, `email_verified`, and `allowed_domains`, provisions or attaches the workspace member, and sets a server-side `vs_session` cookie.

Responses: `200` — auth payload (`auth_method: "oidc"`); `400` — invalid/expired/replayed state; `401` — invalid token/signature/claims; `402` — inactive subscription; `403` — non-business plan, unverified email, disallowed domain, or `auto_provision: false`; `404` — unknown/disabled SSO slug; `502` — IdP error.

## Demo capture

### `POST /v1/demo-captures/fixture`

Build a deterministic synthetic demo capture fixture for a given integer `seed` (only `synthetic.invalid` / `example.test` emails, zero live credentials).

Responses: `200` — `SyntheticDemoFixture` JSON; `401` — unauthorized; `422` — validation error.

### `POST /v1/demo-captures/script`

Generate a repeatable Playwright `.mjs` runner script (with `page.route` synthetic fixtures, `locator.boundingBox()`, and visible failure hooks) from a `seed` and optional custom `DemoCapturePlan`. Rejects non-synthetic emails or secret-shaped tokens without echoing them.

Responses: `200` — `{plan, fixture, script, script_sha256}`; `401` — unauthorized; `422` — validation or synthetic-data guard error.

### `POST /v1/demo-captures/plan-crop`

Compute control-tracked vertical crop windows (`1080x1920` default) guaranteeing 100% of each step's `target_box` remains inside the safe frame (`control_in_frame_ratio == 1.0`).

Responses: `200` — `{crop_windows, all_controls_in_frame, ...}`; `401` — unauthorized; `422` — box out of viewport or cannot fit within safe margins.

### `POST /v1/demo-captures/runs`

Execute a repeatable synthetic demo capture pipeline for the authenticated tenant in a bounded CPU slot: captures scripted steps with assertions, plans control-tracked `1080x1920` crops, synthesizes synced narration WAVs and captions, builds canonical `Timeline`s with `Asset` `Provenance` (`source="demo-capture"`, `license="synthetic-first-party"`), renders H.264/AAC MP4s, and runs `ffprobe`/volume/caption/highlight verification. On broken UI assertions, persists `diagnostic_frame.png` (vivid red failure banner) and `failure_report.json` under the failed run and returns `422`.

Responses: `201` — sanitized run summary with `artifacts`, `provenance`, and `verification`; `401` — unauthorized; `422` — synthetic-data guard or visible assertion failure (with `run_id`, `diagnostic_artifact`, `report_artifact`); `429` — CPU concurrency limit reached.

### `GET /v1/demo-captures/runs`

List demo capture runs belonging to the authenticated tenant (`limit`, `offset`).

Responses: `200` — array of sanitized run summaries; `401` — unauthorized.

### `GET /v1/demo-captures/runs/{run_id}`

Inspect one owned demo capture run, its available artifacts, error metadata (if failed), and verification summary.

Responses: `200` — sanitized run detail; `401` — unauthorized; `404` — unknown or cross-tenant `run_id`.

### `GET /v1/demo-captures/runs/{run_id}/timeline`

Return the canonical `Timeline` JSON (query param `variant=vertical|landscape`, default `vertical`) with full `Asset` `Provenance` for an owned demo capture run.

Responses: `200` — `Timeline` JSON; `401` — unauthorized; `404` — unknown, missing variant, or cross-tenant `run_id`.

### `GET /v1/demo-captures/runs/{run_id}/verify`

Return the sanitized `verify.json` report (`ffprobe` codec/dimensions/fps/duration, `mean_volume_db`, `caption_word_coverage`, and per-step `control_in_frame_ratio` / `highlight_visible`) for an owned demo capture run.

Responses: `200` — verification report JSON; `401` — unauthorized; `404` — unknown, failed/unverified, or cross-tenant `run_id`.

### `GET /v1/demo-captures/runs/{run_id}/artifacts/{artifact_name}`

Download a verified artifact (`demo_vertical_1080x1920.mp4`, `demo_landscape_1920x1080.mp4`, `timeline.json`, `captions.srt`, `capture_runner.mjs`, `verify.json`, `diagnostic_frame.png`, `failure_report.json`) from an owned demo capture run. Rejects traversal and symlinks with `404`.

Responses: `200` — artifact bytes; `401` — unauthorized; `404` — unknown artifact, traversal/symlink, or cross-tenant `run_id`.

## General research sources & originality

### `POST /v1/research/sources/fetch`

Fetch an approved public HTTPS web page (`kind: "web_page"`) or RSS/Atom feed (`kind: "feed"`) with SSRF validation (blocking loopback, RFC1918, cloud metadata/link-local, CGNAT, non-global IPs, and unapproved domains), per-hop manual redirect validation (`max_redirects`), streaming size cap (`max_bytes`), bounded `timeout_s`, and XML `<!DOCTYPE`/`<!ENTITY` rejection. Approved domains come from `allowed_domains` and/or a tenant-owned `channel_id`'s `config.research_sources`. Persists canonical SHA-256 checksums and UTC `fetched_at` timestamps scoped to the caller's tenant.

Responses: `201` — `ResearchFetchOut`; `404` — unknown or cross-tenant `channel_id`; `422` — SSRF/domain/size/redirect/XML violation or missing allowlist; `502`/`504` — upstream fetch error or timeout.

### `GET /v1/research/sources`

List stored research sources belonging to the authenticated tenant (optional `channel_id`, `kind`, `limit`, `offset` filters).

Responses: `200` — `list[ResearchSourceOut]`; `404` — unknown or cross-tenant `channel_id`.

### `GET /v1/research/sources/{source_ref}`

Retrieve one stored research source by UUID or tenant-scoped `source_id`, including cleaned `body`, `content_sha256`, and `fetched_at`.

Responses: `200` — `ResearchSourceDetailOut`; `404` — missing or cross-tenant source.

### `DELETE /v1/research/sources/{source_ref}`

Delete a stored research source owned by the authenticated tenant.

Responses: `204` — deleted; `404` — missing or cross-tenant source.

### `POST /v1/research/claims/verify`

Deterministically verify claim-to-source links against stored tenant sources (and/or inline `sources`), requiring exact verbatim whitespace-normalized excerpts, matching SHA-256 checksums, and retrieval timestamps. Returns verified links and rejected/unsupported claims; when `strict: true`, rejects requests with any unsupported claim using HTTP `422`.

Responses: `200` — `ClaimAuditOut`; `422` — validation error or unsupported claims under `strict: true`.

### `POST /v1/research/originality/check`

Check a candidate script's title, opening hook, script body, and factual claims for repetition against a tenant-owned channel's job history (`channel_id`), optional inline `history`, and verbatim source-copy containment against tenant-owned `source_ids` and/or inline `sources`. When `strict: true`, rejects repetitive or copied scripts with HTTP `422`.

Responses: `200` — `OriginalityCheckOut`; `404` — unknown or cross-tenant `channel_id` or `source_id`; `422` — validation error or originality failure under `strict: true`.

### `POST /v1/researched-scripts/generate`

Run researched script mode (VS-15-004) for any non-medical science/psychology (or medical) topic: reuses the research agent, claim sheet (`FactSheet` with study, author, and year whenever the source gives them, combining scholarly OpenAlex/Crossref/PubMed sources and any tenant-owned VS-12-005 `source_ids`), verifier (at most one rewrite before failing with a user-facing reason if an unsupported claim remains), and optional reference-outline structure rubric (from `outline` or a PR `#335` `format_profile`; evaluated by rubric, never word counts). Paid calls count against the tenant LLM budget ledger. Persists a tenant-owned `ResearchedScriptRun`.

Responses: `201` — `ResearchedScriptRunDetailOut` (`status`: `"passed"` or `"failed"`, with user-facing `error`, `citations`, `fact_sheet`, `verification`, and `rubric`); `404` — unknown or cross-tenant `source_id`; `422` — invalid input or failed verification under `strict: true`; `429` — monthly LLM budget exceeded; `503` — OpenRouter API key not configured.

### `POST /v1/researched-scripts/rubric`

Evaluate a candidate researched script (by stored `run_id` or inline `script` + `fact_sheet`) against a reference chapter `outline` or `format_profile` using deterministic named-effect/study placement and author/year attribution checks plus an optional temperature-0 rubric judge (`use_judge: true`). Never evaluates structure by counting words.

Responses: `200` — `StructureRubricOut`; `404` — unknown or cross-tenant `run_id`; `422` — validation error or rubric failure under `strict: true`.

### `GET /v1/researched-scripts`

List researched script runs owned by the authenticated tenant (optional `status`: `passed|failed`, `domain`: `general|medical`, `limit`, `offset`).

Responses: `200` — `ResearchedScriptRunOut[]`.

### `GET /v1/researched-scripts/{run_id}`

Inspect one tenant-owned researched script run including its `fact_sheet`, `script`, `verification`, `citations`, `outline`, `rubric`, and any user-facing failure `error`.

Responses: `200` — `ResearchedScriptRunDetailOut`; `404` — missing or cross-tenant run.

### `DELETE /v1/researched-scripts/{run_id}`

Delete a tenant-owned researched script run.

Responses: `204` — deleted; `404` — missing or cross-tenant run.

### `POST /v1/researched-scripts/{run_id}/render`

Queue a real video render job from a verified (`status: "passed"`) researched script run, staging its verified `research.json`, `verification.json`, and cited `script.json` so the rendered video includes cited source cards and `description.txt`. Refuses runs that failed verification (`422` with the user-facing reason).

Responses: `202` — `JobOut`; `404` — missing or cross-tenant run; `422` — run did not pass verification or invalid render option; `429` — quota or concurrency limit.

### `GET /v1/dialogues/voices`

List valid speaker voices and default speaker presets for multi-speaker podcast/dialogue and AI news scripts on this server's active TTS provider. Reports `consent_required_prefixes` (`["voicebox:"]`).

Responses: `200` — `DialogueVoicesOut` (`tts_provider`, `default_dialogue_speakers`, `default_news_speakers`, `voices`, `consent_required_prefixes`).

### `POST /v1/dialogues`

Create a multi-speaker podcast/dialogue script (`mode: "dialogue"`) or a source-cited AI news script (`mode: "news"`) without charging render quota. Accepts explicit `speakers` (distinct voices required in dialogue mode; `consent_attestation` required for any `voicebox:` voice), explicit `turns` or `markup` (`Speaker: line [visual note] <break 500ms>`), inline public `https://` `sources`, and/or 1–5 public `https://` RSS/Atom `feed_urls` fetched with SSRF, redirect, size, and timeout guards. News mode requires at least one public HTTPS source and generates a `description` citing every source URL.

Responses: `201` — `DialogueOut`; `422` — validation error (missing news sources, non-HTTPS/private URL, duplicate dialogue speaker voices, unknown voice, missing Voicebox consent attestation, or medical topic); `429` — per-tenant dialogue script limit reached; `502` — upstream RSS/Atom feed fetch failed.

### `GET /v1/dialogues`

List this tenant's dialogue and AI news scripts, newest first. Optional `mode` (`dialogue` or `news`) and `limit` (`1`–`100`, default `50`).

Responses: `200` — array of `DialogueOut`.

### `GET /v1/dialogues/{dialogue_id}`

Read one tenant-owned dialogue or AI news script, including its speakers, turns, cited sources, and formatted description.

Responses: `200` — `DialogueOut`; `404` — unknown or cross-tenant dialogue script.

### `PATCH /v1/dialogues/{dialogue_id}`

Edit `title`, `speakers`, `turns` or `markup`, or `sources` before rendering. Recomputes the source-citing `description` automatically.

Responses: `200` — updated `DialogueOut`; `404` — unknown or cross-tenant dialogue script; `409` — dialogue script has already been rendered to a live or succeeded job; `422` — validation error.

### `DELETE /v1/dialogues/{dialogue_id}`

Delete a tenant-owned dialogue or AI news script. Any video job already rendered from it is kept.

Responses: `204` — deleted; `404` — unknown or cross-tenant dialogue script.

### `POST /v1/dialogues/{dialogue_id}/render`

Queue a multi-speaker video job (`JobOut`) for a dialogue or AI news script; monthly render quota is charged here. Synthesizes each turn with its assigned speaker voice, optionally prefixes burned-in captions with the active speaker's name (`show_speaker_labels`, default `true`), and for news/sourced scripts writes `description.txt`, preserves the `Sources:` block in `metadata.json`, and appends a closing `Sources` card to the rendered timeline.

Responses: `202` — `JobOut`; `404` — unknown or cross-tenant dialogue script; `409` — already rendered to a non-failed/non-cancelled job; `422` — validation error; `429` — concurrency or quota limit reached.
## Motion-graphics scenes

Create, validate, preview, and render animated text and diagram scenes on the native `video_studio.graphics` + Pillow/FFmpeg stack (default `1080x1920`, H.264 `yuv420p` + synthesized AAC stereo audio verified by `ffprobe`). Every tenant-scoped scene resource enforces strict `404` cross-tenant isolation.

### `GET /v1/motion-graphics/templates`

List all bundled motion-graphics templates (`kinetic_text`, `diagram`, `bar_chart_d3`, `counter`, `filmstyles`, `pixelfx`, `three_title`), their sub-layouts/variants, licenses, examples, and runtime renderer availability (`pillow`, `chromium`).

Responses: `200` — `{"templates": [...], "count": 7}`.

### `GET /v1/motion-graphics/templates/{template_id}`

Inspect one bundled motion-graphics template.

Responses: `200` — template object; `404` — unknown template.

### `POST /v1/motion-graphics/validate`

Validate a `MotionGraphicsSceneSpec` without saving it.

Responses: `200` — `{"valid": bool, "template": ..., "frame_count": ..., "duration_ms": ..., "renderer_resolved": ..., "errors": [...]}`.

### `POST /v1/motion-graphics/scenes`

Create a saved tenant-owned motion-graphics scene (`name`, optional `description`, and validated `spec`).

Responses: `201` — `MotionSceneOut`; `409` — duplicate scene name within this tenant; `422` — invalid spec; `429` — per-tenant scene limit reached.

### `GET /v1/motion-graphics/scenes`

List this tenant's saved motion-graphics scenes, newest first. Optional query params: `template` (filter by template id), `limit` (1–100, default 50).

Responses: `200` — `MotionSceneOut[]`; `422` — unknown `template` filter.

### `GET /v1/motion-graphics/scenes/{scene_id}`

Fetch one saved motion-graphics scene.

Responses: `200` — `MotionSceneOut`; `404` — unknown or cross-tenant scene.

### `PATCH /v1/motion-graphics/scenes/{scene_id}`

Update `name`, `description`, and/or `spec` (increments `version`).

Responses: `200` — `MotionSceneOut`; `404` — unknown or cross-tenant scene; `409` — duplicate name; `422` — empty update or invalid spec.

### `DELETE /v1/motion-graphics/scenes/{scene_id}`

Delete a saved motion-graphics scene and remove its rendered artifacts from storage.

Responses: `204`; `404` — unknown or cross-tenant scene.

### `POST /v1/motion-graphics/scenes/{scene_id}/preview`

Render a single PNG preview frame at optional timestamp `t_s` (defaults to midpoint). Optional `include_png_b64: true` embeds the PNG bytes in base64.

Responses: `200` — `MotionPreviewOut`; `404` — unknown or cross-tenant scene; `422` — `t_s` out of range.

### `POST /v1/motion-graphics/scenes/{scene_id}/render`

Render the saved motion-graphics scene to a playable H.264 `yuv420p` + AAC MP4 verified by `ffprobe` (duration within 150 ms, audible audio track, measured frame motion). Optional body overrides: `renderer` (`auto`, `pillow`, `chromium`), `audio_cue` (`auto`, `whoosh`, `pop`, `hit`, `typewriter`, `ui_click`, `riser`, `silent`).

Responses: `200` — `MotionRenderOut` (includes `receipt` and `ffprobe` telemetry); `404` — unknown or cross-tenant scene; `503` — `chromium` renderer explicitly requested when unavailable.

### `GET /v1/motion-graphics/scenes/{scene_id}/artifacts/{filename}`

Download a rendered artifact (`output.mp4` or `preview.png`) for a tenant-owned motion-graphics scene.

Responses: `200` — binary file; `404` — unknown filename, not yet rendered, unknown scene, or cross-tenant scene.
## Example gallery and remixable sample projects (VS-09-006)

First-party curated Video Studio sample showcase projects with mandatory verified provenance (`procedural`, `tts`, `video-studio-gallery`), deterministic `540x960` poster cards, `'Use this'` prefill payloads (`topic`, `template`, `voice`, `script`, `scenes`), and strictly `404`-isolated tenant remix workspaces with verified `1080x1920@30fps` H.264+AAC MP4 rendering. CLI: `video-studio gallery`.

### `GET /v1/gallery/samples`

List curated first-party Video Studio gallery samples with mandatory provenance, poster/video URLs, and prefill links. Optional query parameters: `category`, `template_id`.

Responses: `200` — array of `GallerySampleOut`; `401` — unauthorized.

### `GET /v1/gallery/samples/{sample_id}`

Inspect one curated first-party gallery sample, including its ordered scenes, formatted script, caption style, and provenance.

Responses: `200` — `GallerySampleDetailOut`; `404` — unknown sample ID.

### `GET /v1/gallery/samples/{sample_id}/poster.png`

Return the deterministic `540x960` PNG poster card for a curated gallery sample.

Responses: `200` — `image/png`; `404` — unknown sample ID.

### `GET /v1/gallery/samples/{sample_id}/video`

Stream the verified `1080x1920@30fps` H.264+AAC first-party sample showcase MP4 (materialized and verified on first request).

Responses: `200` — `video/mp4`; `404` — unknown sample ID.

### `POST /v1/gallery/samples/{sample_id}/prefill`

Build a ready-to-submit `'Use this'` prefill payload (`topic`, `template`, `voice`, `script`, `scenes`, `caption_style`, `duration_target_s`, `provenance_summary`) from a curated sample, with optional validated `topic`, `template`, and `voice` overrides. Rejects unknown templates/voices and prohibited third-party URLs (`docs/MEDIA_RIGHTS.md`).

Responses: `200` — `GalleryPrefillOut`; `404` — unknown sample ID; `422` — validation or media-rights error.

### `POST /v1/gallery/remixes`

Create a tenant-isolated remix draft prefilled from a curated gallery sample (`sample_id` plus optional `title`, `topic`, `template`, `voice`, `script`).

Responses: `201` — `GalleryRemixOut`; `404` — unknown sample ID; `422` — validation or media-rights error.

### `GET /v1/gallery/remixes`

List remix drafts owned by the authenticated tenant, newest first.

Responses: `200` — array of `GalleryRemixOut`.

### `GET /v1/gallery/remixes/{remix_id}`

Inspect one owned remix draft. Unknown, traversal, or cross-tenant IDs always return `404`.

Responses: `200` — `GalleryRemixOut`; `404` — unknown or cross-tenant remix.

### `PATCH /v1/gallery/remixes/{remix_id}`

Update an owned remix draft's `title`, `topic`, `template`, `voice`, `script`, or `scenes`.

Responses: `200` — `GalleryRemixOut`; `404` — unknown or cross-tenant remix; `422` — validation or media-rights error.

### `DELETE /v1/gallery/remixes/{remix_id}`

Delete an owned remix draft and remove its rendered local artifacts.

Responses: `200` — `{"remix_id": "...", "deleted": true}`; `404` — unknown or cross-tenant remix.

### `POST /v1/gallery/remixes/{remix_id}/render`

Render an owned remix draft into a verified `1080x1920@30fps` H.264+AAC MP4 with burned-in captions, audible narration, and verified first-party asset provenance.

Responses: `200` — updated `GalleryRemixOut` with `status: "rendered"` and `verification`; `404` — unknown or cross-tenant remix; `422` — validation or verification error.

### `GET /v1/gallery/remixes/{remix_id}/video`

Stream the rendered MP4 for an owned remix draft.

Responses: `200` — `video/mp4`; `404` — unknown, unrendered, or cross-tenant remix.

### `GET /v1/gallery/remixes/{remix_id}/verify`

Return the ffprobe, loudness, frame-variance, and first-party asset provenance verification report for an owned rendered remix.

Responses: `200` — verification JSON object; `404` — unknown, unrendered, or cross-tenant remix.
## Trend and idea research

Official-API trend research, topic suggestions with explicit source attribution, YouTube outlier discovery, and reference video inspection. Uses only the official **YouTube Data API v3** (`search.list`, `videos.list`, `channels.list`, `playlistItems.list`); scraping is never performed. A tenant's sealed YouTube Data API key (`PUT /v1/intel/youtube-key`) takes precedence over the server's `VS_YOUTUBE_DATA_API_KEY` and is not subject to the server key's per-plan daily quota (`VS_YOUTUBE_DAILY_QUOTA_FREE`, `VS_YOUTUBE_DAILY_QUOTA_PRO`, `VS_YOUTUBE_DAILY_QUOTA_BUSINESS`). Saved reports are isolated per tenant and automatically expire after 30 days.

### `POST /v1/intel/trends`

Suggest deduplicated, ranked video topics from official YouTube Data API v3 search and outlier baselines, with explicit source attribution (`source.provider`, `source.license_type`, `source.video_id`, `source.video_url`, `source.channel_title`, `source.views`, `source.outlier_score`, `source.views_per_sub`) on every suggestion.

Request body (`application/json`, required): `queries` (1–5 strings, 1–200 chars each), optional `per_query` (1–50, default `25`), `min_views` (>= 0, default `10000`), `shorts` (`include` | `exclude` | `only`, default `include`), `max_topics` (1–50, default `10`), and `channel_id` (optional tenant-owned channel profile UUID used to filter out that channel's forbidden and recently used topics).

Responses: `201` — `TrendReportOut` (persisted under the tenant's intel directory for 30 days); `401` — unauthorized; `404` — unknown or cross-tenant `channel_id`; `422` — validation error; `429` — daily YouTube quota exceeded (with `Retry-After` when server-key capped); `503` — YouTube Data API key not configured or upstream error.

### `GET /v1/intel/trends`

List this tenant's saved trend research reports (newest first, enforcing 30-day retention).

Responses: `200` — array of `TrendReportSummary`; `401` — unauthorized.

### `GET /v1/intel/trends/{report_id}`

Inspect one saved trend research report owned by the authenticated tenant.

Responses: `200` — `TrendReportOut`; `401` — unauthorized; `404` — unknown, expired, or cross-tenant report.

### `DELETE /v1/intel/trends/{report_id}`

Delete one saved trend research report owned by the authenticated tenant.

Responses: `204` — deleted; `401` — unauthorized; `404` — unknown, expired, or cross-tenant report.

### `POST /v1/intel/outliers`

Discover YouTube videos that outperform their own channel's recent median upload views via official YouTube Data API v3.

Request body (`application/json`, required): `queries` (1–5 strings, 1–200 chars each), optional `per_query` (1–50, default `25`), `min_views` (>= 0, default `100000`), `shorts` (`include` | `exclude` | `only`, default `include`).

Responses: `201` — `OutlierReportOut` (persisted per tenant for 30 days); `401` — unauthorized; `422` — validation error; `429` — daily quota exceeded; `503` — YouTube Data API key not configured or upstream error.

### `GET /v1/intel/outliers`

List this tenant's saved YouTube outlier discovery reports (newest first, enforcing 30-day retention).

Responses: `200` — array of `ReportSummary`; `401` — unauthorized.

### `GET /v1/intel/outliers/{report_id}`

Inspect one saved YouTube outlier report owned by the authenticated tenant.

Responses: `200` — `OutlierReportOut`; `401` — unauthorized; `404` — unknown, expired, or cross-tenant report.

### `DELETE /v1/intel/outliers/{report_id}`

Delete one saved YouTube outlier report owned by the authenticated tenant.

Responses: `204` — deleted; `401` — unauthorized; `404` — unknown, expired, or cross-tenant report.

### `GET /v1/intel/reference`

Inspect one YouTube reference video's metadata, statistics, channel subscribers, and description chapters via official YouTube Data API v3 (`videos.list` + `channels.list`, 2 quota units).

Parameters: query `url` (required) — YouTube `watch`, `youtu.be`, or `/shorts/` URL, or an 11-character video ID.

Responses: `200` — `ReferenceMetadata`; `401` — unauthorized; `404` — video not found or unavailable; `422` — invalid URL or video ID; `429` — daily quota exceeded; `503` — YouTube Data API key not configured or upstream error.

### `GET /v1/intel/quota`

Return the authenticated tenant's daily UTC YouTube Data API quota usage (`utc_day`, `key_source`: `"tenant" | "server" | null`, `units_used`, `units_reserved`, `units_left`, `daily_limit`).

Responses: `200` — `ResearchQuota`; `401` — unauthorized.

### `PUT /v1/intel/youtube-key`

Store a tenant-owned YouTube Data API v3 key (sealed at rest with AES-256-GCM bound to the tenant UUID), or pass `{"api_key": null}` to clear it. The key is never returned or logged.

Responses: `204` — stored or cleared; `401` — unauthorized; `422` — invalid key format; `503` — key could not be sealed.

## Free public tools (zero-login search traffic & workspace promotion)

### `GET /tools`

Zero-login public HTML directory page listing the four free search-traffic creator tools (`script-generator`, `hook-generator`, `safe-zone-checker`, `srt-vtt-converter`). Rate-limited per IP (IPv4 `/32`, IPv6 `/64`).

Responses: `200` — `text/html`; `429` — rate limit exceeded (`Retry-After`).

### `GET /tools/{tool_slug}`

Zero-login public HTML page for one free tool (`script-generator`, `hook-generator`, `safe-zone-checker`, or `srt-vtt-converter`). Rate-limited per IP. Platform video downloader/ripper slugs are explicitly rejected per `docs/MEDIA_RIGHTS.md`.

Responses: `200` — `text/html`; `404` — unknown tool slug; `422` — prohibited platform video downloader/scraper slug; `429` — rate limit exceeded (`Retry-After`).

### `GET /v1/public-tools`

Unauthenticated public catalog of the four free search-traffic tools, their per-IP rate limits, supported templates, hook angles, 9:16 platforms, subtitle formats, offline fallback status, and media-rights policy (`platform_video_downloaders_allowed: false`).

Responses: `200` — JSON catalog; `429` — rate limit exceeded (`Retry-After`).

### `POST /v1/public-tools/script`

Generate a structured 9:16 short-form video script (`hook`, `body`, `cta` scenes with `[visual: ...]` cues and duration/word estimates) with no login required. Rate-limited per IP and cost-capped: uses the deterministic `offline_fallback` generator whenever no LLM key is configured (or if an optional LLM hook fails). Rejects third-party platform URLs (YouTube, TikTok, Instagram, X/Twitter, Vimeo, Twitch, Reddit, Facebook) and download/rip/scrape actions per `docs/MEDIA_RIGHTS.md`.

Request body (`application/json`): `topic` (3–300 chars), optional `target_duration_s` (15–180, default `45`), `tone` (default `"bold"`), `template_id`, `audience` (default `"general creators"`), `action`.

Responses: `200` — script JSON (`mode`, `fallback_used`, `template`, `scenes`, `formatted_script`, `word_count`, `estimated_duration_s`, `caption_cue_count`); `422` — validation error or prohibited third-party media source; `429` — rate limit exceeded (`Retry-After`).

### `POST /v1/public-tools/hooks`

Generate 1–10 multi-angle opening hooks (`<= 3.0s` spoken time across `curiosity_gap`, `contrarian`, `quantified_proof`, `mistake_warning`, `story_open`) with no login required. Rate-limited per IP; uses deterministic `offline_fallback` when no LLM key is set. Rejects third-party platform URLs and download/rip actions per `docs/MEDIA_RIGHTS.md`.

Request body (`application/json`): `topic` (3–300 chars), optional `count` (1–10, default `5`), `angles`, `action`.

Responses: `200` — hooks JSON (`mode`, `fallback_used`, `count`, `hooks`); `422` — validation error or prohibited source; `429` — rate limit exceeded (`Retry-After`).

### `POST /v1/public-tools/safe-zone/check`

Audit candidate 9:16 `overlay_boxes` (`label`, `x`, `y`, `width`, `height` on `1080x1920`) and/or a base64-encoded PNG/JPEG frame (`image_base64`, up to 10 MiB) against TikTok, YouTube Shorts, and Instagram Reels UI chrome occlusion zones with no login required. Rate-limited per IP.

Request body (`application/json`): at least one of `overlay_boxes` or `image_base64`; optional `platforms` (`tiktok`, `youtube_shorts`, `instagram_reels`), `pixel_danger_threshold` (default `0.025`), `action`.

Responses: `200` — safe-zone report (`all_platforms_safe`, `universal_safe_rect`, per-platform `safe`, `occluded_ratio`, `image_danger_energy_ratio`, `encroached_zones`, `safe_rect`, `recommended_y_ratio`, `recommended_max_width_ratio`); `413` — image exceeds 10 MiB; `422` — invalid input or prohibited action; `429` — rate limit exceeded (`Retry-After`).

### `POST /v1/public-tools/safe-zone/guide.png`

Render an annotated `1080x1920` 9:16 PNG safe-zone guide highlighting TikTok, YouTube Shorts, and Instagram Reels UI chrome, the universal safe rectangle, and any candidate `overlay_boxes` over an optional `image_base64` frame. No login required; rate-limited per IP.

Responses: `200` — `image/png`; `413` — image exceeds 10 MiB; `422` — invalid input or prohibited action; `429` — rate limit exceeded (`Retry-After`).

### `POST /v1/public-tools/subtitles/convert`

Strictly validate monotonic timestamps and losslessly convert subtitles between SubRip (`.srt`) and WebVTT (`.vtt`) with no login required. Rate-limited per IP; payload capped at 512 KiB. Rejects malformed timestamps, missing `WEBVTT` headers, reversed/overlapping cues, and prohibited third-party platform downloader URLs (`docs/MEDIA_RIGHTS.md`).

Request body (`application/json`): `payload`, `target_format` (`"srt"` or `"vtt"`), optional `source_format` (`"auto"`, `"srt"`, `"vtt"`), `action`.

Responses: `200` — converted subtitles JSON (`source_format`, `target_format`, `cue_count`, `duration_ms`, `content`); `413` — payload exceeds 512 KiB; `422` — malformed/overlapping cues or prohibited source; `429` — rate limit exceeded (`Retry-After`).

### `POST /v1/public-tools/artifacts`

Promote a public-tool output into the authenticated tenant's isolated workspace (`Authorization: Bearer <api-key>`). Rejects third-party platform downloader content (`422`) and returns `404` if an explicit `artifact_id` belongs to another tenant.

Request body (`application/json`): `tool_kind` (`script`, `hooks`, `safe_zone`, `subtitles`), `title` (1–160 chars), `payload` (JSON object), optional `artifact_id`.

Responses: `201` — `PublicArtifactOut`; `401` — unauthorized; `404` — explicit `artifact_id` belongs to another tenant; `422` — invalid input or prohibited media source.

### `GET /v1/public-tools/artifacts`

List this authenticated tenant's saved public-tool artifacts, newest first. Optional query parameter: `tool_kind` (`script`, `hooks`, `safe_zone`, `subtitles`).

Responses: `200` — array of `PublicArtifactOut`; `401` — unauthorized.

### `GET /v1/public-tools/artifacts/{artifact_id}`

Fetch one saved public-tool artifact owned by the authenticated tenant.

Responses: `200` — `PublicArtifactOut`; `401` — unauthorized; `404` — unknown, malformed, or another tenant's `artifact_id`.

### `DELETE /v1/public-tools/artifacts/{artifact_id}`

Delete one saved public-tool artifact owned by the authenticated tenant.

Responses: `200` — `{"artifact_id": "<id>", "deleted": true}`; `401` — unauthorized; `404` — unknown, malformed, or another tenant's `artifact_id`.

## Music videos with beat and lyric sync

Create and render vertical music videos (`VS-10-010`) where scene cuts land on beats detected by `librosa` (ISC) within one frame and lyric captions are timed per word by local ASR (`faster-whisper`). Only rights-attested tenant media library audio (`POST /v1/media` with `category="music"` and validated `RightsAttestation`) or commercially licensed tracks from the configured effects library are accepted. Another tenant's project, audio item, scene visual, or caption font always returns `404`.

### `GET /v1/music-videos/capabilities`

Report `librosa` (ISC) beat detection availability and version, `faster-whisper` ASR availability, supported caption styles, transitions, canvas defaults, and available licensed effects-library tracks.

Responses: `200` — capability JSON object.

### `POST /v1/music-videos`

Create a beat-synced music video project from exactly one of `audio_media_id` (a tenant-owned rights-attested `music` item from `POST /v1/media`) or `licensed_track_id`. Runs `librosa` (ISC) beat and section detection to build contiguous frame-exact `beat_cuts` (every interior cut within one frame of its detected beat). Optional fields: `scene_media_ids` (tenant `image`/`clip`/`logo` IDs cycled across beat cuts), `fps` (`12..60`, default `30`), `width`/`height` (default `1080x1920`), `cut_every_n_beats` (`1..32`, default `1`), `start_beat` (`0..1000`), `transition` (`none` or xfade name), `caption_style` (default `sweep`), `caption_font`, `caption_emoji`, `visuals`, `lyrics_language`, `max_duration_s`, `sync_lyrics` (boolean; if `true`, runs ASR immediately).

Responses: `201` — `MusicVideoOut`; `404` — unknown or cross-tenant audio, scene media, licensed track, or caption font; `422` — validation or missing rights attestation; `429` — per-tenant limit reached; `503` — `librosa` or ASR unavailable.

### `GET /v1/music-videos`

List this tenant's music video projects, newest first. Query: `limit` (`1..100`, default `50`).

Responses: `200` — array of `MusicVideoOut`.

### `GET /v1/music-videos/{music_video_id}`

Fetch one tenant-owned music video project with its `beat_analysis`, `beat_cuts`, `alignment` report, and `lyrics`.

Responses: `200` — `MusicVideoOut`; `404` — unknown or cross-tenant id.

### `PATCH /v1/music-videos/{music_video_id}`

Update `title`, `scene_media_ids`, `fps`, `width`, `height`, `cut_every_n_beats`, `start_beat`, `transition`, `caption_style`, `caption_font`, `caption_emoji`, `visuals`, `lyrics_language`, or `max_duration_s`. Recomputes frame-exact `beat_cuts`.

Responses: `200` — updated `MusicVideoOut`; `404` — unknown or cross-tenant id; `409` — a render job is currently `queued` or `running`; `422` — empty update or invalid fields.

### `DELETE /v1/music-videos/{music_video_id}`

Delete a tenant-owned music video project. Any previously rendered job remains intact.

Responses: `204`; `404` — unknown or cross-tenant id.

### `POST /v1/music-videos/{music_video_id}/analyze`

Re-run `librosa` (ISC) beat and section analysis on the project's audio source and rebuild frame-exact `beat_cuts`. Optional body overrides: `fps`, `cut_every_n_beats`, `start_beat`, `sr` (`8000..48000`), `hop_length` (`64..4096`).

Responses: `200` — updated `MusicVideoOut`; `404` — unknown or cross-tenant id; `409` — active render job; `503` — `librosa` unavailable.

### `POST /v1/music-videos/{music_video_id}/sync-lyrics`

Run local ASR (`faster-whisper`) on the project's audio source to produce per-word timestamps (`words`) and grouped lyric caption cues (`cues`). Optional body: `{"language": "en"}`.

Responses: `200` — updated `MusicVideoOut`; `404` — unknown or cross-tenant id; `409` — active render job; `503` — ASR unavailable.

### `GET /v1/music-videos/{music_video_id}/beats`

Return the project's `beat_analysis`, frame-exact `beat_cuts`, and `alignment` verification report (`max_error_frames`, `max_error_ms`, `within_one_frame`).

Responses: `200` — `MusicVideoBeatsOut`; `404` — unknown or cross-tenant id.

### `GET /v1/music-videos/{music_video_id}/lyrics`

Return the project's ASR-timed lyrics. Query: `format=json|srt|vtt` (default `json`).

Responses: `200` — JSON `LyricsDataOut`, `application/x-subrip` (`srt`), or `text/vtt` (`vtt`); `404` — unknown or cross-tenant id.

### `POST /v1/music-videos/{music_video_id}/render`

Queue a `kind: "music_video"` render job (`202 JobOut`, supports `Idempotency-Key`, enforces tenant concurrency and monthly render quotas). Optional body overrides: `fps`, `cut_every_n_beats`, `start_beat`, `transition`, `caption_style`, `caption_font`, `caption_emoji`, `resync_lyrics`. The worker renders a canonical 1080x1920 H.264 + AAC MP4 with beat-aligned scene cuts, full song audio, and burned-in ASR-timed lyric captions, plus `beats.json`, `lyrics.json`, `captions.srt`, `captions.vtt`, `timeline.json`, and `verify.json`.

Responses: `202` — `JobOut`; `404` — unknown or cross-tenant resource; `409` — active render job or idempotency conflict; `422` — invalid options; `429` — quota or concurrency limit; `503` — storage or queue unavailable.

## Google Drive folder automation (`drive.file` least-privilege)

### `POST /v1/gdrive/oauth/authorize-url`

Build a PKCE `S256` Google OAuth 2.0 authorization URL locked strictly to the least-privilege `https://www.googleapis.com/auth/drive.file` scope (with optional identity scopes `openid`, `email`, `profile`). Sets `include_granted_scopes=false` and rejects any broader Drive scope (`drive`, `drive.readonly`, `drive.metadata*`, `drive.appdata`, `drive.scripts`, etc.) or non-HTTPS `redirect_uri` with `422`.

Responses: `200` — `{"authorize_url": "...", "scopes": [...]}`; `422` — invalid scope, redirect URI, state, or PKCE challenge.

### `POST /v1/gdrive/connections`

Save a tenant-supplied Google Drive OAuth connection after verifying least-privilege `drive.file` scopes (and optionally verifying the token live against Google's `tokeninfo` endpoint when `verify_remote_scopes: true`). Tokens are encrypted at rest with AES-256-GCM bound to the tenant ID and are never returned in responses.

Responses: `201` — `DriveConnectionOut` (metadata only, no tokens); `422` — empty token or disallowed/missing `drive.file` scope; `502` — upstream Google `tokeninfo` error.

### `GET /v1/gdrive/connections`

List this tenant's Google Drive OAuth connections (metadata only; tokens are never returned).

Responses: `200` — array of `DriveConnectionOut`.

### `GET /v1/gdrive/connections/{connection_id}`

Inspect one tenant-owned Google Drive OAuth connection (metadata only).

Responses: `200` — `DriveConnectionOut`; `404` — unknown or cross-tenant connection ID.

### `PATCH /v1/gdrive/connections/{connection_id}`

Rotate OAuth access/refresh tokens for a tenant-owned Google Drive connection and re-verify least-privilege `drive.file` scopes.

Responses: `200` — updated `DriveConnectionOut`; `404` — unknown or cross-tenant connection ID; `422` — invalid token or forbidden scope.

### `DELETE /v1/gdrive/connections/{connection_id}`

Delete a tenant-owned Google Drive OAuth connection and its cascading folder watches.

Responses: `200` — `{"deleted": true, "connection_id": "..."}`; `404` — unknown or cross-tenant connection ID.

### `POST /v1/gdrive/watches`

Create a watched Google Drive input/output folder pair referencing an owned connection. Enforces `input_folder_id != output_folder_id`, Drive ID sanitization, valid `template`, `voice`, and `clips_count` (`1..10`), and derives quota limits from the tenant's active plan.

Responses: `201` — `DriveWatchOut`; `404` — unknown or cross-tenant `connection_id`; `422` — identical input/output folder IDs, invalid Drive ID, or invalid template/voice.

### `GET /v1/gdrive/watches`

List this tenant's watched Google Drive folder pairs.

Responses: `200` — array of `DriveWatchOut`.

### `GET /v1/gdrive/watches/{watch_id}`

Inspect one tenant-owned Google Drive folder watch.

Responses: `200` — `DriveWatchOut`; `404` — unknown or cross-tenant watch ID.

### `PATCH /v1/gdrive/watches/{watch_id}`

Update a watched folder pair's `name`, `template`, `voice` (or `clear_voice: true`), `clips_count`, or `paused` state.

Responses: `200` — updated `DriveWatchOut`; `404` — unknown or cross-tenant watch ID; `422` — no fields supplied or invalid settings.

### `DELETE /v1/gdrive/watches/{watch_id}`

Delete a tenant-owned Google Drive folder watch.

Responses: `200` — `{"deleted": true, "watch_id": "..."}`; `404` — unknown or cross-tenant watch ID.

### `POST /v1/gdrive/watches/{watch_id}/sync`

Poll the watched Drive `input_folder_id` using the tenant's `drive.file` OAuth credentials, skip `studio_generated=true` outputs and previously processed revisions idempotently, stream new videos within the tenant plan's upload cap, validate and catalog them via the tenant media library, and queue render jobs. Requires `rights_attested: true`.

Responses: `200` — `DriveWatchCycleOut`; `404` — unknown or cross-tenant watch ID; `422` — missing rights attestation or disallowed scope; `502` — upstream Google Drive API error.

### `GET /v1/gdrive/items`

List Google Drive sync items for the authenticated tenant, optionally filtered by query parameter `watch_id`.

Responses: `200` — array of `DriveSyncItemOut`; `404` — `watch_id` belongs to another tenant or does not exist.

### `GET /v1/gdrive/items/{item_id}`

Inspect one tenant-owned Google Drive sync item, including its state, associated `job_id`, and any written-back Drive file IDs.

Responses: `200` — `DriveSyncItemOut`; `404` — unknown or cross-tenant item ID.

### `POST /v1/gdrive/items/{item_id}/writeback`

Upload a succeeded job's rendered `output.mp4` (plus optional `captions.srt` and provenance `manifest.json`) into the watch's `output_folder_id` via multipart Drive v3 upload tagged with `appProperties.studio_generated="true"`. Requires explicit approval (`approved: true`).

Responses: `200` — `DriveWritebackOut`; `404` — unknown or cross-tenant sync item or associated job; `409` — associated job is not `succeeded` or `output.mp4` is missing; `422` — `approved` is not `true` or scope check failed; `502` — upstream Google Drive API error.

## Consistent characters & photo-to-effect clips

Train a tenant-owned consistent character once (reusing the native VS-14 SVG rig + pose-sheet stack, VS-15 doodle character-lock sheets, or consented photo references) and reuse it across multiple jobs via `character_id` in `POST /v1/jobs`. Render single-image photo-to-effect MP4 clips through the canonical FFmpeg timeline renderer (`video_studio.render`). Photos depicting real people require an explicit timezone-aware `consent_attestation` (`who`, `when`, `scope`, `confirmed: true`). Cross-tenant lookups return `404`.

### `GET /v1/characters/rigs`

List the built-in commercial-safe VS-14 SVG character rigs (`bobbin`, `stilt`, `tuff`) with part lists, mouth shapes, rights records, and pose-sheet SHA-256 digests.

Responses: `200` — array of `RigSummaryOut`.

### `POST /v1/characters`

Create a tenant-owned consistent character definition (`kind`: `rig`, `doodle`, or `photo_reference`). When `depicts_real_person` is `true` (default for `photo_reference`), `consent_attestation` (`who`, timezone-aware `when`, `scope`, `confirmed: true`) is required. Commercial-license `rights_basis` values only (`original`, `customer-owned`, `cleared-commercial-license`, `public-domain`).

Responses: `201` — `CharacterOut`; `422` — missing/invalid consent, unknown rig, invalid doodle sheet, or disallowed rights basis.

### `GET /v1/characters`

List this tenant's active consistent characters, newest first, including dynamic `jobs_used_count`, `recent_job_ids`, `reference_count`, and `storage_bytes`.

Responses: `200` — array of `CharacterOut`.

### `GET /v1/characters/{character_id}`

Fetch one tenant-owned consistent character by UUID.

Responses: `200` — `CharacterOut`; `404` — unknown, malformed, deleted, or cross-tenant character id.

### `PATCH /v1/characters/{character_id}`

Update mutable metadata (`name`, `description`, `appearance_notes`, `default_voice`) or `consent_attestation` on a tenant-owned character.

Responses: `200` — updated `CharacterOut`; `404` — unknown or cross-tenant character id; `422` — invalid consent or field values.

### `DELETE /v1/characters/{character_id}`

Soft-delete a tenant-owned consistent character and unlink its stored reference photos, custom rig, and pose sheet.

Responses: `200` — `{"deleted": true, "id": "<character_id>"}`; `404` — unknown or cross-tenant character id.

### `PUT /v1/characters/{character_id}/references`

Upload a verified PNG, JPEG, or WebP reference photo (raw image bytes as the request body; up to 25 MiB, <= 25 MP, up to 8 references per character). Query parameters: `filename`, `label`.

Responses: `200` — updated `CharacterOut`; `404` — unknown or cross-tenant character id; `413` — exceeds 25 MiB; `422` — unsupported/corrupt image or missing real-person consent.

### `PUT /v1/characters/{character_id}/rig`

Attach a custom VS-14 layered SVG rig (`svg_text`) and `RigManifest` (`manifest`) validated through `video_studio.anim.rig.check_rig` (refuses DOCTYPE/ENTITY, mismatched viewBox, or missing part/mouth/eye ids).

Responses: `200` — updated `CharacterOut`; `404` — unknown or cross-tenant character id; `422` — `check_rig` validation failure or non-rig character kind.

### `POST /v1/characters/{character_id}/train`

Compile/train a character's immutable SHA-256 identity pack and pose/reference sheet PNG once for cross-job reuse. Body: `{"force": false}`. Calling again with unchanged inputs and `force: false` is idempotent (`retrained: false`, `training_version` unchanged).

Responses: `200` — `{"character": CharacterOut, "retrained": bool}`; `404` — unknown or cross-tenant character id; `422` — missing references/custom rig or missing real-person consent.

### `GET /v1/characters/{character_id}/pose-sheet`

Download the trained character's verified pose/reference sheet PNG (`image/png`).

Responses: `200` — `image/png`; `404` — unknown, untrained, tampered, or cross-tenant character id.

### `GET /v1/photo-effects/presets`

List supported photo-to-effect presets (`ken_burns_zoom_in`, `ken_burns_zoom_out`, `cinematic_push`, `dramatic_pull`, `pan_left`, `pan_right`, `parallax_drift`, `noir_push`, `warm_glow`, `static_portrait`) and their canonical `VisualClip.motion` camera moves.

Responses: `200` — array of `PhotoEffectPresetOut`.

### `POST /v1/photo-effects`

Render a verified H.264 + AAC playable MP4 photo-to-effect clip from one image (`character_id`, `source_media_id`, or `image_base64`) through the canonical `video_studio.render` stack. Enforces `consent_attestation` when `depicts_real_person` is `true` and refuses non-commercial model hints.

Responses: `201` — `PhotoEffectClipOut` (includes `verify` ffprobe measurements and `provenance`); `404` — unknown or cross-tenant `character_id`/`source_media_id`; `422` — invalid effect/duration/aspect/fps, missing consent, or disallowed model/rights.

### `POST /v1/photo-effects/upload`

Render a verified H.264 + AAC playable MP4 photo-to-effect clip directly from a `multipart/form-data` uploaded PNG/JPEG/WebP image (`file`, `effect`, `duration_s`, `aspect`, `fps`, `caption_text`, `depicts_real_person`, `consent_who`, `consent_when`, `consent_scope`, `consent_attested_by`, `rights_basis`).

Responses: `201` — `PhotoEffectClipOut`; `413` — exceeds 25 MiB; `422` — invalid image, missing real-person consent, or invalid parameters.

### `GET /v1/photo-effects`

List this tenant's rendered photo-to-effect clips, newest first.

Responses: `200` — array of `PhotoEffectClipOut`.

### `GET /v1/photo-effects/{clip_id}`

Fetch one tenant-owned photo-to-effect clip including `verify` measurements and `provenance`.

Responses: `200` — `PhotoEffectClipOut`; `404` — unknown, deleted, or cross-tenant clip id.

### `GET /v1/photo-effects/{clip_id}/files/{filename}`

Download `output.mp4` (`video/mp4`, SHA-256 verified) or `verify.json` (`application/json`) for a tenant-owned photo-to-effect clip.

Responses: `200` — artifact bytes; `404` — unknown, tampered, disallowed filename, or cross-tenant clip id.

### `DELETE /v1/photo-effects/{clip_id}`

Soft-delete a tenant-owned photo-to-effect clip and unlink its stored media files.

Responses: `200` — `{"deleted": true, "id": "<clip_id>"}`; `404` — unknown or cross-tenant clip id.
### `GET /v1/longform/policy`

Return this tenant plan's long-form 16:9 policy, `max_video_seconds`, monthly render quota usage, concurrency limits, supported orientations, and `decision_ref` (`docs/DECISIONS.md`).

Responses: `200` — policy JSON object; `401` — unauthorized.

### `GET /v1/longform/templates`

List built-in 16:9 long-form templates (`landscape-explainer`, `landscape-documentary`, `landscape-chaptered`) plus this tenant's custom templates declaring a 16:9 landscape canvas or `allows_longform=true`, each annotated with `effective_max_duration_s` and `allowed_on_plan`.

Responses: `200` — array of long-form template descriptors; `401` — unauthorized.

### `POST /v1/longform/validate`

Dry-run validate a long-form 16:9 request (`template`, `orientation`, `target_duration_s`, `chapters`, or `script`) against both template declarations and the tenant plan's `max_video_seconds` and monthly render quota without queuing a job.

Responses: `200` — `{valid, allowed, template, orientation, aspect_ratio, canvas, effective_max_duration_s, estimated_duration_s, quota, decision_ref, errors}`; `401` — unauthorized; `404` — another tenant's custom template; `422` — schema validation error.

### `POST /v1/longform/jobs`

Queue a 16:9 long-form video job (canonical 16:9 timeline pipeline or multi-chapter resumable episode). Supports optional `Idempotency-Key` header (`409` on payload mismatch). Enforces template 16:9 / `allows_longform` declarations (`422` for 9:16 short templates), plan entitlement (`403` on shorts-only plans per `docs/DECISIONS.md`), `max_video_seconds`, and monthly/concurrency quotas (`429` with `Retry-After`).

Responses: `202` — long-form `JobOut` with `orientation`, `aspect_ratio`, `canvas`, `mode`, `effective_max_duration_s`, and `decision_ref`; `401` — unauthorized; `403` — plan does not allow long-form; `404` — another tenant's custom template; `409` — idempotency conflict; `422` — validation error; `429` — quota or concurrency limit reached.

### `GET /v1/longform/jobs`

List this tenant's long-form 16:9 jobs (newest first; optional `limit` 1–100 and `status` filter).

Responses: `200` — array of long-form job objects; `401` — unauthorized.

### `GET /v1/longform/jobs/{job_id}`

Inspect one tenant-owned long-form 16:9 job.

Responses: `200` — long-form job object; `401` — unauthorized; `404` — unknown or cross-tenant job.

### `POST /v1/longform/jobs/{job_id}/cancel`

Cancel a queued or running tenant-owned long-form 16:9 job (releasing concurrency slots and reserved render quota).

Responses: `200` — updated long-form job object; `401` — unauthorized; `404` — unknown or cross-tenant job.

### `GET /v1/longform/jobs/{job_id}/verify`

Return the parsed `verify.json` report (ffprobe-verified dimensions, orientation, aspect ratio, codecs, duration, SHA-256, and plan metadata) for a succeeded tenant-owned long-form job.

Responses: `200` — `verify.json` object; `401` — unauthorized; `404` — unknown, cross-tenant, or missing `verify.json`; `409` — job has not succeeded.

### `GET /v1/longform/jobs/{job_id}/files/{filename}`

Download a verified artifact (`output.mp4`, `captions.srt`, `captions.vtt`, `timeline.json`, `metadata.json`, `verify.json`, `verification.json`, or `package.json`) from a succeeded tenant-owned long-form job. Rejects path traversal and symlinks with `404`.

Responses: `200` — file bytes; `401` — unauthorized; `404` — unknown, cross-tenant, or invalid artifact; `409` — job has not succeeded.
### `POST /v1/intel/reference-profiles`

Queue a tenant-scoped `reference_profile` job that measures a reference video's duration, resolution, fps, hard cuts per minute, shot-length distribution (`median`, `mean`, `p10`, `p90`), spoken word count / WPM, and chapters directly via `ffprobe` and `ffmpeg` scene detection. Analysis-only (`provenance: "reference-analysis-only"`); reference media can never be rendered into an output video.

Request body (`application/json`, required): exactly one of `upload_id` (ready video upload UUID owned by this tenant) or `media_url` (public direct HTTP(S) media URL, or an allow-listed platform URL when `VS_REFERENCE_DOWNLOADS=true`), plus optional `transcript`, `chapters`, and `scene_threshold` (`(0, 1]`, default `0.30`). Supports `Idempotency-Key`.

Responses: `202` — `JobOut`; `401` — unauthorized; `404` — upload not found or cross-tenant; `409` — upload not ready, audio-only upload, or idempotency key conflict; `422` — invalid input or disabled/disallowed platform URL; `429` — concurrency limit reached; `503` — server signing secret or storage unavailable.

### `GET /v1/intel/reference-profiles`

List completed measured reference profiles owned by the authenticated tenant (newest first).

Parameters: query `limit` (`1..50`, default `20`).

Responses: `200` — array of `ProfileSummary`; `401` — unauthorized.

### `GET /v1/intel/reference-profiles/{profile_id}`

Inspect one completed measured reference profile (`id`, `provenance`, `profile`) owned by the authenticated tenant.

Responses: `200` — `ReferenceProfileOut`; `401` — unauthorized; `404` — unknown, deleted, or cross-tenant profile; `503` — profile storage unavailable.

### `DELETE /v1/intel/reference-profiles/{profile_id}`

Delete one saved measured reference profile and purge its private analysis files (`profile.json`, `format.json`, sampled frames, and evidence) for the authenticated tenant.

Responses: `204` — deleted; `401` — unauthorized; `404` — unknown, already deleted, or cross-tenant profile.

### `POST /v1/intel/format-profiles`

Extract a reusable, schema-validated `FormatProfile` (hook pattern, section beats with runtime shares, retention devices, tone/voice notes, CTA, WPM target, visual recipe) from a completed reference profile or pasted transcript via one budget-reserved model call.

Request body (`application/json`, required): `reference_profile_id` and/or `transcript`, plus optional `url_or_id` for YouTube chapter metadata.

Responses: `201` — `FormatOut`; `401` — unauthorized; `404` — reference profile not found or cross-tenant; `409` — analysis already running for this reference; `422` — missing transcript or prompt too long; `429` — budget or rate limit exceeded; `503` — agent model unavailable.

### `GET /v1/intel/format-profiles`

List saved format profiles owned by the authenticated tenant (newest first).

Parameters: query `limit` (`1..50`, default `20`).

Responses: `200` — array of `FormatSummary`; `401` — unauthorized.

### `GET /v1/intel/format-profiles/{profile_id}`

Inspect one saved format profile owned by the authenticated tenant.

Responses: `200` — `FormatOut`; `401` — unauthorized; `404` — unknown or cross-tenant format profile.

### `POST /v1/intel/topic-demand`

Measure search demand and trend slope for 1–5 topics via the opt-in paid intel provider (`VS_INTEL_PROVIDER=http`). Calls are metered through the tenant's monthly LLM/intel call budget.

Request body (`application/json`, required): `topics` (1–5 strings), optional `geo` (`""` or 2-letter uppercase country code), `timeframe` (default `today_3m`).

Responses: `200` — array of `TopicMeasurement`; `401` — unauthorized; `422` — validation error; `503` — paid intel provider off, budget exhausted, or upstream unavailable.

### `POST /v1/intel/niche`

Expand and rank long-tail topic candidates for a niche via the opt-in paid intel provider (`VS_INTEL_PROVIDER=http`). Calls are metered through the tenant's monthly LLM/intel call budget.

Request body (`application/json`, required): `niche`, optional `seeds` (up to 4), `forbidden_topics` (up to 10), `language` (default `en`).

Responses: `200` — array of `NicheCandidate`; `401` — unauthorized; `422` — validation error; `503` — paid intel provider off, budget exhausted, or upstream unavailable.

## Talking AI avatar presenters

### `GET /v1/avatars/stock`

List first-party commercially licensed stock talking avatars (`Apache-2.0`, synthetic presenters, no personal-likeness consent required).

Responses: `200` — `list[StockAvatarOut]`; `401` — unauthorized.

### `GET /v1/avatars/stock/{avatar_id}`

Fetch details for one stock talking avatar by slug.

Responses: `200` — `StockAvatarOut`; `404` — unknown stock avatar.

### `GET /v1/avatars/providers`

List supported commercial lip-sync providers (`native_lipsync` Apache-2.0, `musetalk_http` MIT, `heygen_api` Commercial API) along with this tenant's connection state, approval flag, and optional tenant-configured `cost_per_minute_usd`. Non-commercial models (`wav2lip`, `sadtalker`) are prohibited.

Responses: `200` — `list[AvatarProviderOut]`.

### `PUT /v1/avatars/providers/{provider}`

Configure tenant-supplied HTTPS endpoint (`netguard` SSRF-validated), sealed API key, explicit `approved_for_live_calls` flag, and optional `cost_per_minute_usd` for an external commercial lip-sync provider (`musetalk_http` or `heygen_api`).

Responses: `200` — `AvatarProviderOut`; `422` — unsupported, non-commercial, or unsafe URL.

### `DELETE /v1/avatars/providers/{provider}`

Disconnect a tenant's configured external lip-sync provider.

Responses: `204` — disconnected; `404` — provider not configured for this tenant.

### `POST /v1/avatars/custom`

Register a tenant-private custom talking avatar from a portrait image (`image_base64`). Requires `license_attestation` and a structured timezone-aware `consent_attestation` from the person depicted (enforced server-side), enforces VS-10-011 `voice_consent_attestation` for `voicebox:` profiles, and rejects public-figure impersonation attempts.

Responses: `201` — `CustomAvatarOut`; `422` — missing/invalid consent, impersonation violation, or invalid image/voice.

### `GET /v1/avatars/custom`

List this tenant's private custom consented avatars.

Responses: `200` — `list[CustomAvatarOut]`.

### `GET /v1/avatars/custom/{avatar_id}`

Fetch one tenant-private custom avatar. Another tenant's key receives `404`.

Responses: `200` — `CustomAvatarOut`; `404` — missing or cross-tenant avatar.

### `DELETE /v1/avatars/custom/{avatar_id}`

Delete one tenant-private custom avatar and remove its stored portrait file. Another tenant's key receives `404`.

Responses: `204` — deleted; `404` — missing or cross-tenant avatar.

### `POST /v1/avatars/scenes`

Create a talking AI avatar presenter scene (`scene_type: "avatar"`) using a stock avatar slug or tenant-owned custom avatar UUID. Enforces commercial-licensed lip-sync providers, `voicebox:` voice consent attestation, mandatory AI-generated watermark text, and anti-impersonation checks, and computes a dynamic cost estimate from tenant-configured pricing (no hard-coded prices).

Responses: `201` — `AvatarSceneOut`; `404` — unknown or cross-tenant avatar; `422` — non-commercial provider, missing voice consent, missing AI disclosure watermark, or impersonation violation.

### `GET /v1/avatars/scenes`

List this tenant's talking avatar scenes (optional `avatar_id`, `status`, and `limit` query filters).

Responses: `200` — `list[AvatarSceneOut]`.

### `GET /v1/avatars/scenes/{scene_id}`

Fetch one talking avatar scene. Another tenant's key receives `404`.

Responses: `200` — `AvatarSceneOut`; `404` — missing or cross-tenant scene.

### `PATCH /v1/avatars/scenes/{scene_id}`

Update a talking avatar scene and re-validate license, consent, watermark, and anti-impersonation rules. Another tenant's key receives `404`.

Responses: `200` — `AvatarSceneOut`; `404` — missing or cross-tenant scene; `422` — validation or policy violation.

### `DELETE /v1/avatars/scenes/{scene_id}`

Delete a talking avatar scene and its rendered artifacts. Another tenant's key receives `404`.

Responses: `204` — deleted; `404` — missing or cross-tenant scene.

### `POST /v1/avatars/scenes/{scene_id}/render`

Render an avatar scene to a verified H.264/AAC MP4 (default `1080x1920`, 9:16) with audio-driven lip-sync, burned-in captions, mandatory visual AI-disclosure watermark, MP4 container AI-generated metadata tags (verified by `ffprobe`), `metadata.json`, `provenance.json`, `captions.srt`, and `preview.png`. External commercial providers require tenant credentials and explicit `approve_external_provider: true`. Set `async_job: true` to queue an `avatar_render` worker job.

Responses: `200` — `AvatarRenderOut`; `403` — missing external credentials or live-call approval; `404` — missing or cross-tenant scene; `422` — policy or license violation.

### `GET /v1/avatars/scenes/{scene_id}/disclosure`

Inspect the mandatory AI-generated disclosure metadata and cryptographic provenance digest for an avatar scene. Another tenant's key receives `404`.

Responses: `200` — `AvatarDisclosureOut`; `404` — missing or cross-tenant scene.

### `GET /v1/avatars/scenes/{scene_id}/artifacts/{filename}`

Download a rendered avatar scene artifact (`output.mp4`, `preview.png`, `metadata.json`, `provenance.json`, or `captions.srt`). Another tenant's key receives `404`.

Responses: `200` — artifact bytes; `404` — unrendered, unknown filename, or cross-tenant scene.

### `GET /v1/voice-studio/models`

List commercial-licensed voice cloning, voice design, and voice changer models (`openvoice-v2`, `voicebox-clone`, `qwen3-tts-clone`, `chatterbox-tts`, `kokoro-design`, `qwen3-tts-design`, `voicebox-design`) alongside the explicitly blocked non-commercial model policy (`xtts-v2`, `fish-speech-cc-by-nc`, etc.). Optional query filter: `capability=clone|design|change`.

Responses: `200` — `VoiceModelsCatalogOut`.

### `GET /v1/voice-studio/consent-phrase`

Generate a deterministic, tenant-bound account-holder consent phrase (`phrase_id`, `phrase_text`, `policy`, duration bounds) for the caller to record and upload before cloning their own voice. Optional query param: `speaker_name` (screened against public-figure impersonation).

Responses: `200` — `ConsentPhraseOut`; `422` — public-figure impersonation rejected.

### `GET /v1/voice-studio/voices`

List this tenant's private cloned and designed custom voices (`custom:<uuid>`). Optional query filter: `kind=cloned|designed`. Tenant-private: never returns another tenant's voices.

Responses: `200` — `list[CustomVoiceOut]`.

### `POST /v1/voice-studio/voices/clone`

Clone the account holder's own voice using a commercial-licensed model. Enforces server-side: `consent_attestation.is_account_holder: true`, `consent_attestation.attested: true`, valid tenant-bound `consent_phrase_id`, a separate ready audio `consent_recording_upload_id` verified for audible non-silent speech, a matching `recorded_transcript`, a ready audio `sample_upload_id`, commercial-only `model_id`, and no impersonation of public figures. Generates a watermarked WAV preview and canonical `provenance.json` + `consent_attestation.json`.

Responses: `201` — `CustomVoiceOut`; `404` — unknown or cross-tenant upload; `409` — upload not ready; `422` — consent, license, impersonation, or audio validation error; `429` — custom voice limit reached.

### `POST /v1/voice-studio/voices/design`

Design a reusable tenant-private synthetic voice from a text `description` (and optional acoustic overrides: `gender`, `age_group`, `accent`, `tone`, `pitch_semitones`, `pace`, `warmth`, `language`) using a commercial-licensed voice design model (`kokoro-design`, `qwen3-tts-design`, `voicebox-design`). Rejects public-figure impersonation prompts. Produces a watermarked WAV preview and canonical `provenance.json`.

Responses: `201` — `CustomVoiceOut`; `422` — license, impersonation, or validation error; `429` — custom voice limit reached.

### `GET /v1/voice-studio/voices/{voice_id}`

Inspect one tenant-private custom voice (accepts bare UUID or `custom:<uuid>`), including commercial license, watermark ID, consent attestation summary, and provenance.

Responses: `200` — `CustomVoiceOut`; `404` — missing or another tenant's voice.

### `PATCH /v1/voice-studio/voices/{voice_id}`

Update a tenant-private custom voice's `name`, `description`, or acoustic parameters (`pitch_semitones`, `pace`, `warmth`). Re-screens text against public-figure impersonation and refreshes the cached preview when acoustic traits change.

Responses: `200` — `CustomVoiceOut`; `404` — missing or another tenant's voice; `422` — impersonation or validation error.

### `DELETE /v1/voice-studio/voices/{voice_id}`

Permanently delete a tenant-private custom voice from the database and scrub all on-disk files (preview, provenance, consent record).

Responses: `204` — deleted; `404` — missing or another tenant's voice.

### `GET /v1/voice-studio/voices/{voice_id}/preview`

Download the watermarked, AI-disclosure-tagged WAV preview for one tenant-private custom voice.

Responses: `200` — `audio/wav`; `404` — missing or another tenant's voice.

### `POST /v1/voice-studio/voices/{voice_id}/synthesize`

Synthesize speech with a tenant-private cloned or designed voice (`text`, optional `speed` 0.7–1.3), returning base64 WAV audio, SHA-256, duration, watermark ID, commercial license, and full provenance.

Responses: `200` — `VoiceSynthesizeOut`; `404` — missing or another tenant's voice; `422` — invalid input.

### `POST /v1/voice-studio/change`

Voice changer on an uploaded audio or video file (`source_upload_id`, `target_voice_id`, mandatory `consent_attestation`, optional `model_id` and `pitch_shift_semitones`). Converts audio uploads into watermarked WAV and video uploads into H.264/AAC MP4 with converted speech and embedded container AI disclosure metadata.

Responses: `201` — `VoiceChangeRunOut`; `404` — unknown or cross-tenant `source_upload_id` or `custom:<uuid>` target voice; `409` — upload not ready; `422` — missing/unattested consent, non-commercial model, or impersonation.

### `GET /v1/voice-studio/changes`

List this tenant's voice-changer conversion runs (`limit` 1–200, default 50).

Responses: `200` — `list[VoiceChangeRunOut]`.

### `GET /v1/voice-studio/changes/{run_id}`

Inspect one tenant-private voice-changer conversion run, including output hash, watermark ID, consent attestation, and provenance.

Responses: `200` — `VoiceChangeRunOut`; `404` — missing or another tenant's run.

### `GET /v1/voice-studio/changes/{run_id}/output`

Download the watermarked converted WAV audio or MP4 video produced by a voice-changer run.

Responses: `200` — `audio/wav` or `video/mp4`; `404` — missing or another tenant's run.

### `DELETE /v1/voice-studio/changes/{run_id}`

Delete a tenant-private voice-changer conversion run and scrub its stored output artifact from disk.

Responses: `204` — deleted; `404` — missing or another tenant's run.
## Custom avatar of yourself (VS-10-005)

Enroll a tenant-private AI avatar of the account holder strictly from **both** the account holder's own recorded video (probed with `ffprobe` for valid video + audio streams) **and** a separate recorded consent statement (probed with `ffprobe` + `volumedetect` for audible speech, bound to a timezone-aware `SelfAvatarConsentAttestation` with `account_holder_confirmed: true`). Public figures, third-party likenesses, and non-commercial lip-sync models (`wav2lip`, `sadtalker`, `roop`, etc.) are rejected server-side with `422`. Custom/cloned `voicebox:` voices reuse the VS-10-011 `voicebox` + `voice_consent_attestation` rules. Every rendered MP4 embeds AI-generated disclosure metadata in MP4 container tags, burns a visible AI disclosure watermark and captions onto every frame, writes `provenance.json` + `metadata.json` + `captions.srt` + `preview.png`, and can be permanently deleted on request along with all source and consent recordings. Another tenant's key receives `404` for every resource.

### `GET /v1/self-avatars/consent-template`

Return the canonical first-person consent statement template, recording duration/volume requirements, supported commercial lip-sync providers, prohibited non-commercial providers, and VS-10-011 Voicebox consent rules.

Responses: `200` — `SelfAvatarConsentTemplateOut`; `401` — unauthorized.

### `POST /v1/self-avatars`

Enroll a custom avatar of the account holder from a recorded video (`source_video_upload_id` or `source_video_base64`) and a separate audible recorded consent statement (`consent_recording_upload_id` or `consent_recording_base64`), plus `consent_attestation` (`account_holder_name`, `account_holder_confirmed: true`, first-person `spoken_statement`, timezone-aware `recorded_at`, `rights_confirmation`, `consent_method`).

Responses: `201` — `SelfAvatarOut`; `401` — unauthorized; `404` — unknown or cross-tenant upload; `409` — upload not ready; `422` — missing/silent/invalid recording, missing consent, non-self/public-figure likeness, or invalid voice/Voicebox consent.

### `GET /v1/self-avatars`

List this tenant's custom self-avatars, newest first. Query: `limit` (1–100, default 50).

Responses: `200` — array of `SelfAvatarOut`; `401` — unauthorized.

### `GET /v1/self-avatars/{avatar_id}`

Inspect one custom self-avatar owned by the authenticated tenant.

Responses: `200` — `SelfAvatarOut`; `401` — unauthorized; `404` — unknown or another tenant's self-avatar.

### `PATCH /v1/self-avatars/{avatar_id}`

Update mutable defaults (`name`, `description`, `default_voice`, `voice_consent_attestation`, `style_preset`, `watermark_text`) on an owned self-avatar. Anti-impersonation, AI disclosure watermark token, and VS-10-011 Voicebox consent rules still apply.

Responses: `200` — `SelfAvatarOut`; `401` — unauthorized; `404` — unknown or cross-tenant; `422` — validation error.

### `DELETE /v1/self-avatars/{avatar_id}`

Deletion on request: permanently delete the self-avatar record, all associated render records, and every stored file on disk (source video, consent recording, extracted portrait, and all rendered MP4/artifact directories).

Responses: `200` — `SelfAvatarDeletionReceiptOut` (`deleted`, `avatar_id`, `deleted_at`, `renders_removed`, `files_removed`, `source_video_purged`, `consent_recording_purged`); `401` — unauthorized; `404` — unknown or cross-tenant.

### `GET /v1/self-avatars/{avatar_id}/consent`

Inspect the recorded consent attestation, consent recording SHA-256 digest, duration, measured audio volume, and source video SHA-256 for an owned self-avatar.

Responses: `200` — `SelfAvatarConsentOut`; `401` — unauthorized; `404` — unknown or cross-tenant.

### `GET /v1/self-avatars/{avatar_id}/media/{kind}`

Download stored source media for an owned self-avatar. `kind` must be `portrait.png`, `source_video`, or `consent_recording`.

Responses: `200` — binary file stream; `401` — unauthorized; `404` — unknown or cross-tenant; `422` — invalid `kind`.

### `POST /v1/self-avatars/{avatar_id}/renders`

Render a talking-head video MP4 (`1080x1920` 30 fps H.264 + AAC by default) from the enrolled self-avatar using a commercially licensed lip-sync provider (`native_self_lipsync`, Apache-2.0). Embeds AI-generated disclosure metadata in MP4 container tags, burns captions and a visible AI disclosure watermark pill, and writes `preview.png`, `metadata.json`, `provenance.json`, and `captions.srt`.

Responses: `201` — `SelfAvatarRenderOut`; `401` — unauthorized; `404` — unknown or cross-tenant avatar; `422` — non-commercial provider, missing Voicebox consent, impersonation content, or validation error.

### `GET /v1/self-avatars/{avatar_id}/renders`

List renders produced by an owned self-avatar, newest first. Query: `limit` (1–100, default 50).

Responses: `200` — array of `SelfAvatarRenderOut`; `401` — unauthorized; `404` — unknown or cross-tenant avatar.

### `GET /v1/self-avatars/{avatar_id}/renders/{render_id}`

Inspect one render produced by an owned self-avatar.

Responses: `200` — `SelfAvatarRenderOut`; `401` — unauthorized; `404` — unknown or cross-tenant.

### `GET /v1/self-avatars/{avatar_id}/renders/{render_id}/provenance`

Inspect the AI-generated disclosure, consent linkage (`consent_recording_sha256`, `source_video_sha256`), commercial model license, and SHA-256 output provenance manifest for one render.

Responses: `200` — `SelfAvatarProvenanceOut`; `401` — unauthorized; `404` — unknown or cross-tenant.

### `GET /v1/self-avatars/{avatar_id}/renders/{render_id}/artifacts/{filename}`

Download a render artifact (`output.mp4`, `preview.png`, `metadata.json`, `provenance.json`, or `captions.srt`) for an owned render.

Responses: `200` — file download; `401` — unauthorized; `404` — unknown or cross-tenant; `422` — invalid `filename`.

### `DELETE /v1/self-avatars/{avatar_id}/renders/{render_id}`

Permanently delete one self-avatar render record and its artifact directory on disk.

Responses: `200` — `SelfAvatarRenderDeletionReceiptOut`; `401` — unauthorized; `404` — unknown or cross-tenant.

### `GET /v1/music/models`

List verified commercial-use AI music models (`commercial_use_permitted: true`), their license identifiers and summaries (backed by `docs/licenses/AI_MUSIC_MODELS.md`), operator-configured per-second pricing (or `null` with `price_reason` when unconfigured), server availability, the explicitly blocked non-commercial model list (e.g., Meta MusicGen CC-BY-NC-4.0), and the authenticated tenant's plan duration cap and monthly track quota usage.

Responses: `200` — `MusicModelsResponseOut`.

### `POST /v1/music/estimate`

Dry-run validation and cost/quota estimate for an AI music generation request (`prompt`, `model_id`, `duration_s`, `mood`, `genre`, optional `bpm`, `instrumental`). Rejects non-commercial or unknown models, copyrighted lyrics/cover requests, or out-of-plan durations with `422`.

Responses: `200` — `MusicEstimateOut`; `422` — non-commercial/unknown model, copyrighted content request, or invalid duration/mood/genre.

### `POST /v1/music/tracks`

Generate a commercial-licensed original instrumental AI music track (`prompt`, optional `title`, `model_id` default `procedural-music-v1`, `duration_s`, `mood`, `genre`, optional `bpm`, optional `seed`, `instrumental: true`, `approve_paid`, `save_to_library`). Supports `Idempotency-Key` (replays return the existing track; mismatched parameters return `409`). Paid hosted models (`fal`, `replicate`, `elevenlabs`) require `approve_paid: true`, configured credentials, and operator-configured per-second pricing, and reserve/settle spend in the shared `agent_ledger` via `providers/budget.py` (`CostBudget`) plus unified `spend.py` caps.

Responses: `201` — `MusicTrackOut`; `409` — idempotency conflict; `422` — non-commercial/unknown model, missing `approve_paid`, unconfigured paid unit price, or invalid input; `429` — monthly track quota or spend budget cap exceeded (`Retry-After`); `503` — paid provider unconfigured or unavailable.

### `GET /v1/music/tracks`

List generated AI music tracks owned by the authenticated tenant. Optional query filters: `model_id`, `mood`, `genre`, `q` (title/prompt substring), `limit` (`1..200`), `offset`.

Responses: `200` — array of `MusicTrackOut`.

### `GET /v1/music/tracks/{track_id}`

Inspect metadata, commercial license fields, and provenance for one owned AI music track.

Responses: `200` — `MusicTrackOut`; `404` — unknown or cross-tenant track id.

### `GET /v1/music/tracks/{track_id}/audio`

Download the SHA-256 verified WAV audio bytes of an owned AI music track (`audio/wav`, with `X-Music-SHA256` and `X-Music-License` response headers).

Responses: `200` — `audio/wav` binary stream; `404` — unknown, tampered, or cross-tenant track id.

### `POST /v1/music/tracks/{track_id}/save-to-library`

Register an owned AI music track in the Tenant Media Library (`category=music`, `license_basis=cleared-commercial-license`) so it can be reused via `music_media_id` in `POST /v1/jobs`. Idempotent when already linked.

Responses: `200` — `MusicLibraryLinkOut` (`track` + `media_item`); `404` — unknown or cross-tenant track id.

### `POST /v1/music/tracks/{track_id}/render`

Queue a 9:16 video render job (`POST /v1/jobs` semantics, supports `Idempotency-Key`) using this commercial-licensed AI music track as its ducked background music bed (`topic`, optional `template`, `script`, `voice`, `visuals`, `music_gain_db`, `music_duck`).

Responses: `202` — `JobOut`; `404` — unknown or cross-tenant track id; `409` — idempotency conflict; `429` — job concurrency or render quota exceeded.

### `DELETE /v1/music/tracks/{track_id}`

Delete an owned AI music track from the database, local cache, and configured object store.

Responses: `200` — `{"deleted": true, "track_id": "<uuid>"}`; `404` — unknown or cross-tenant track id.

## Owner-attested YouTube and social link imports (VS-09-007)

Import video from a YouTube, TikTok, Instagram, X, Vimeo, LinkedIn, Reddit, Twitch, Facebook, or direct HTTPS media link **only** for content the tenant states they own or hold rights to import and process. Every import enforces server-side rights attestation (`rights_attested: true`, `rights_statement` 10–1000 chars, `attested_by`, `license_basis`), an HTTPS public-IP SSRF guard (`netguard.public_addresses`), dynamic per-plan size and duration limits, and a strict no-DRM circumvention rule. The attestation statement is persisted in PostgreSQL (`link_imports`), returned via `/provenance`, written to `provenance.json`, and propagated into `timeline.json` when the imported video is captioned. Another tenant's key always receives `404`.

### `GET /v1/link-imports/platforms`

List supported platforms, URL hosts, downloader modes (`yt-dlp` for owner-attested social platforms, pinned-IP `http` for direct HTTPS media links), policy flags (`rights_attestation_required: true`, `drm_circumvention_allowed: false`, `ssrf_guard_enabled: true`), and the authenticated tenant's dynamic plan limits (`max_video_bytes`, `max_video_seconds`).

Responses: `200` — `LinkImportPlatformsOut`; `401` — unauthorized.

### `POST /v1/link-imports/inspect`

Validate a link against HTTPS, SSRF public-IP DNS resolution, and single-video platform rules without downloading media.

Request body (`application/json`, required): `url` (public HTTPS URL, max 2048 chars).

Responses: `200` — `LinkImportInspectOut`; `401` — unauthorized; `422` — invalid URL, plain HTTP, embedded credentials, playlist URL, or private/loopback/link-local SSRF address.

### `POST /v1/link-imports`

Queue a rights-attested video link import job (`kind: "link_import"`). Supports `Idempotency-Key` (replaying with a different request returns `409`).

Request body (`application/json`, required): `url` (public HTTPS URL), `rights_attested` (must be explicitly `true`), `rights_statement` (10–1000 chars stating ownership or rights, stored as immutable provenance), `attested_by` (non-empty string, max 160 chars), optional `license_basis` (`owner` | `authorized-license` | `public-domain` | `creative-commons`, default `owner`), optional timezone-aware `attested_at`, `attribution`, `filename`, `create_project` (boolean), `name`, and `folder`.

Responses: `202` — `LinkImportOut`; `401` — unauthorized; `409` — idempotency conflict; `422` — missing/false rights attestation, invalid statement, SSRF violation, or bad URL; `429` — quota or concurrency limit reached.

### `GET /v1/link-imports`

List this tenant's link imports, newest first.

Parameters: optional query `status` (`queued` | `running` | `succeeded` | `failed` | `cancelled`), `platform`, `limit` (1–100, default `50`).

Responses: `200` — array of `LinkImportOut`; `401` — unauthorized; `422` — invalid filter.

### `GET /v1/link-imports/{import_id}`

Inspect one tenant-owned link import, including its status, `job_id`, `upload_id`, `project_id`, verified media metadata, and stored provenance.

Responses: `200` — `LinkImportOut`; `401` — unauthorized; `404` — unknown, deleted, or cross-tenant import.

### `GET /v1/link-imports/{import_id}/provenance`

Inspect the recorded rights attestation statement (`rights_attested`, `rights_statement`, `license_basis`, `attested_by`, `attested_at`, `attribution`), DRM check status (`drm_checked`), source URL/platform, and verified SHA-256 digest.

Responses: `200` — `LinkImportProvenanceOut`; `401` — unauthorized; `404` — unknown, deleted, or cross-tenant import.

### `POST /v1/link-imports/{import_id}/caption`

Queue a 9:16 captioned render job (`POST /v1/jobs` with `source_upload_id`) from a succeeded link import. The render pipeline embeds the link import's recorded rights attestation statement in `timeline.json` and writes `provenance.json` alongside `output.mp4`. Supports `Idempotency-Key`.

Request body (`application/json`, optional fields): `captions` (`CaptionOptions`), `webhook_url`, `webhook_events`.

Responses: `202` — `JobOut`; `401` — unauthorized; `404` — unknown, deleted, or cross-tenant import; `409` — link import has not succeeded yet or idempotency conflict; `422` — invalid caption options; `429` — quota or concurrency limit reached.

### `DELETE /v1/link-imports/{import_id}`

Soft-delete a tenant-owned link import once it is no longer queued or running.

Responses: `204` — deleted; `401` — unauthorized; `404` — unknown, deleted, or cross-tenant import; `409` — link import is still queued or running.

### `GET /v1/schemas/storyboard/1`

Return the published Draft 2020-12 JSON Schema for Storyboard v1 (`schema_version: "1"`).

Responses: `200` — JSON Schema object; `401` — unauthorized.

### `POST /v1/storyboards/validate`

Statelessly validate an untrusted Storyboard v1 JSON payload against schema, scene continuity, target duration, safe zones, speaker consistency, real-person consent attestation, and tenant asset/rights checks, returning every error with an RFC 6901 JSON pointer.

Responses: `200` — `StoryboardValidationResult`; `401` — unauthorized; `413` — payload exceeds 256 KiB.

### `POST /v1/storyboards/draft`

Draft a scene-by-scene Storyboard v1 from a `brief` or `script` using deterministic offline planning (zero paid model calls). Created in `awaiting_approval` status.

Responses: `201` — `StoryboardOut`; `401` — unauthorized; `422` — invalid input; `429` — tenant storyboard limit reached.

### `POST /v1/storyboards/import`

Parse a 7-column Markdown (`md`) or CSV (`csv`) production table into a validated Storyboard v1 (supports `dry_run: true`).

Responses: `201` — `StoryboardOut` (or dry-run preview); `401` — unauthorized; `422` — malformed table or validation error.

### `POST /v1/storyboards`

Create a validated Storyboard v1 planning document owned by the authenticated tenant (starts `awaiting_approval`).

Responses: `201` — `StoryboardOut`; `401` — unauthorized; `404` — referenced upload/asset/media not found; `409` — digest mismatch; `422` — validation error; `429` — tenant storyboard limit reached.

### `GET /v1/storyboards`

List this tenant's saved storyboards, newest first (`limit` 1..100, default 50).

Responses: `200` — array of `StoryboardOut`; `401` — unauthorized.

### `GET /v1/storyboards/{storyboard_id}`

Inspect one owned storyboard, its approval state, scenes, and compiled `RenderSpec v1` if present.

Responses: `200` — `StoryboardOut`; `401` — unauthorized; `404` — unknown or cross-tenant storyboard.

### `PATCH /v1/storyboards/{storyboard_id}`

Update an owned storyboard; any content change increments `revision` and resets approval to `awaiting_approval`.

Responses: `200` — `StoryboardOut`; `401` — unauthorized; `404` — unknown or cross-tenant storyboard; `422` — validation error.

### `DELETE /v1/storyboards/{storyboard_id}`

Delete an owned storyboard.

Responses: `204` — deleted; `401` — unauthorized; `404` — unknown or cross-tenant storyboard.

### `POST /v1/storyboards/{storyboard_id}/validate`

Validate a stored storyboard against schema, semantics, safe zones, speaker/consent rules, and live tenant assets.

Responses: `200` — `StoryboardValidationResult`; `401` — unauthorized; `404` — unknown or cross-tenant storyboard.

### `POST /v1/storyboards/{storyboard_id}/approve`

Approve the current storyboard revision (optionally bound to `content_hash`), unlocking compile and render.

Responses: `200` — `StoryboardOut`; `401` — unauthorized; `404` — unknown or cross-tenant storyboard; `409` — `content_hash` mismatch; `422` — storyboard currently fails validation.

### `POST /v1/storyboards/{storyboard_id}/compile`

Deterministically compile an approved storyboard into a validated `RenderSpec v1`.

Responses: `200` — `StoryboardCompileOut`; `401` — unauthorized; `404` — unknown or cross-tenant storyboard; `409` — storyboard not approved for current revision; `422` — compilation or `RenderSpec` validation error.

### `POST /v1/storyboards/{storyboard_id}/render`

Compile an approved storyboard into `RenderSpec v1` and enqueue a deterministic `timeline_render` job (supports `Idempotency-Key`).

Responses: `202` — `StoryboardRenderOut`; `401` — unauthorized; `404` — unknown or cross-tenant storyboard; `409` — not approved or idempotency conflict; `422` — validation error; `503` — storage unavailable.

### `GET /v1/storyboards/{storyboard_id}/export`

Export an owned storyboard as the 7-column Markdown table (`?format=md`), CSV (`?format=csv`), or JSON (`?format=json`).

Responses: `200` — `text/markdown`, `text/csv`, or `application/json`; `401` — unauthorized; `404` — unknown or cross-tenant storyboard.

### `POST /v1/templates/from-url`

Queue a resumable Style-from-URL analysis job (`fetch -> analyze -> synthesize -> preview`) that inspects a public YouTube, TikTok, Instagram, or direct HTTPS video URL (analysis-only provenance with TTL scratch deletion) and produces an editable VS-08-008 custom template draft, storyboard skeleton, measurement-cited style report, PNG preview frame, and 10–15 s placeholder sample MP4 (see `docs/STYLE_FROM_URL.md`).

Parameters: optional `Idempotency-Key` header (max 128 chars). Request body (`application/json`, required): `url` (public HTTP/HTTPS platform URL or SSRF-checked HTTPS media URL), optional `name` (1–64 chars), optional `render_sample` (default `true`).

Responses: `202` — `StyleFromUrlJob` payload; `401` — unauthorized; `409` — idempotency key conflict; `422` — invalid or SSRF-blocked URL; `429` — daily draft-tier analysis quota or concurrency limit reached (`Retry-After` set); `503` — storage or signing secret unavailable.

### `GET /v1/templates/from-url`

List Style-from-URL analysis jobs owned by the authenticated tenant, newest first.

Parameters: query `limit` (`1..100`, default `20`).

Responses: `200` — array of Style-from-URL job summaries; `401` — unauthorized.

### `GET /v1/templates/from-url/{style_job_id}`

Inspect stage status, progress, completeness (`full` or `partial`), editable template draft, field citations, storyboard skeleton, and preview links for a tenant-owned Style-from-URL job.

Parameters: query `wait_s` (`0..30`, default `0`) for server-side long-polling.

Responses: `200` — Style-from-URL job object; `401` — unauthorized; `404` — unknown or cross-tenant job.

### `GET /v1/templates/from-url/{style_job_id}/events`

Return ordered stage and parallel-agent progress events for a tenant-owned Style-from-URL job.

Responses: `200` — `{id, job_id, status, current_stage, progress, stages, events}`; `401` — unauthorized; `404` — unknown or cross-tenant job.

### `GET /v1/templates/from-url/{style_job_id}/report`

Return the measured video profile, `field_citations`, `unmeasured_defaults`, `storyboard_skeleton`, `format_profile`, and human-readable `report_markdown` for a completed Style-from-URL job.

Responses: `200` — Style-from-URL report object; `401` — unauthorized; `404` — unknown or cross-tenant job; `409` — report not ready yet.

### `PATCH /v1/templates/from-url/{style_job_id}`

Edit or rename any field on the synthesized template draft or storyboard skeleton and immediately regenerate the deterministic preview PNG.

Request body (`application/json`, required): one or more of `id`, `name`, `description`, `caption_style`, `motion_pattern`, `words_per_caption`, `tts_words_per_minute`, `tail_ms`, `transition`, `voice`, `effects`, `storyboard_skeleton`.

Responses: `200` — updated Style-from-URL job object; `401` — unauthorized; `404` — unknown or cross-tenant job; `409` — draft not ready; `422` — validation error or built-in template id collision.

### `POST /v1/templates/from-url/{style_job_id}/save`

Save the reviewed/edited draft into the tenant's VS-08-008 custom template catalog (`GET /v1/templates`).

Request body (`application/json`, optional): optional `id`, `name`, `description`, `overwrite` (default `false`).

Responses: `201` — `{style_job_id, saved_template_id, template}`; `401` — unauthorized; `404` — unknown or cross-tenant job; `409` — draft not ready or template id conflict when `overwrite` is false; `422` — validation error.

### `POST /v1/templates/from-url/{style_job_id}/rerun`

Re-run analysis from any resumable stage (`fetch`, `analyze`, `synthesize`, or `preview`), reusing cached stage artifacts for earlier stages when available.

Request body (`application/json`, optional): `from_stage` (default `"fetch"`), `render_sample` (default `true`).

Responses: `202` — re-queued Style-from-URL job object; `401` — unauthorized; `404` — unknown or cross-tenant job; `409` — job already queued or running; `429` — daily quota or concurrency limit reached; `503` — storage or signing secret unavailable.

### `GET /v1/templates/from-url/{style_job_id}/preview.png`

Download the deterministic 540×960 PNG preview frame rendered for the synthesized template draft.

Responses: `200` — `image/png`; `401` — unauthorized; `404` — unknown job, cross-tenant job, or preview not generated yet.

### `GET /v1/templates/from-url/{style_job_id}/sample.mp4`

Download the playable 10–15 s 1080×1920 placeholder sample MP4 rendered from the synthesized template and storyboard skeleton (uses original procedural placeholder cards and synthesized audio only; never reference footage).

Responses: `200` — `video/mp4`; `401` — unauthorized; `404` — unknown job, cross-tenant job, or sample not generated yet.

### `DELETE /v1/templates/from-url/{style_job_id}`

Delete a Style-from-URL job and purge its cached stage, preview, and scratch artifacts.

Responses: `200` — deleted Style-from-URL job summary; `401` — unauthorized; `404` — unknown or cross-tenant job.


## Channel Studio (faceless channel factory)

Tenant-scoped faceless YouTube channel factory extending `ChannelProfile` and `StyleBible` with a persistent Channel Brain (style frame + perceptual fingerprint, narrator voice, consistent character, 5-beat script template, packaging rules), setup wizard, autonomous episode pipeline with style-drift QA and self-review, multi-topic batches, phone-size thumbnail legibility checks, region-targeted edits, and channel art. Cross-tenant lookups always return `404`.

### `POST /v1/channel-studio/wizard/research-niches`

Rank 1–10 candidate faceless channel niches by outlier multiplier, search volume estimate, demand trend, and evergreen suitability, returning episode ideas for each.

Responses: `200` — ranked candidate niches and `recommended_niche`; `422` — invalid input.

### `POST /v1/channel-studio/wizard/style-frame`

Generate a canonical PNG style frame image from a look prompt and derive its `StyleBible` and perceptual fingerprint for style-drift QA.

Responses: `201` — style frame metadata (`style_frame_id`, `sha256`, `style_bible`, `style_features`, `download_url`); `422` — invalid input.

### `GET /v1/channel-studio/wizard/style-frames/{frame_id}`

Download a tenant-staged wizard style frame PNG.

Responses: `200` — `image/png`; `404` — unknown or cross-tenant frame id.

### `POST /v1/channel-studio/wizard/voice-samples`

Generate 2 contrasting narrator voice samples (default `calm` and `playful`) as playable WAVs for auditioning.

Responses: `201` — two sample descriptors with `sample_id`, `voice_id`, `style`, `duration_ms`, and `download_url`.

### `GET /v1/channel-studio/wizard/voice-samples/{sample_id}`

Download a tenant-staged wizard narrator voice sample WAV.

Responses: `200` — `audio/wav`; `404` — unknown or cross-tenant sample id.

### `POST /v1/channel-studio/channels`

Create a tenant-scoped Channel Studio brain (and sync a versioned `ChannelProfile` + `StyleBible`). Multiple independent channels per tenant are supported.

Responses: `201` — channel brain object; `404` — unknown `style_frame_id` or `character_id`; `409` — duplicate slug; `422` — invalid fields.

### `GET /v1/channel-studio/channels`

List this tenant's Channel Studio brains, newest first.

Responses: `200` — array of channel brain objects.

### `GET /v1/channel-studio/channels/{channel_id}`

Fetch one tenant-owned Channel Studio brain.

Responses: `200` — channel brain object; `404` — unknown or cross-tenant channel id.

### `PATCH /v1/channel-studio/channels/{channel_id}`

Update a Channel Studio brain's look, voice, script template, packaging rules, cadence, or drift-QA thresholds.

Responses: `200` — updated channel brain; `404` — unknown or cross-tenant channel id.

### `DELETE /v1/channel-studio/channels/{channel_id}`

Delete a tenant-owned Channel Studio brain and its stored channel assets.

Responses: `200` — `{"id": "<channel_id>", "deleted": true}`; `404` — unknown or cross-tenant channel id.

### `GET /v1/channel-studio/channels/{channel_id}/style-frame`

Download the channel's canonical style frame PNG.

Responses: `200` — `image/png`; `404` — unknown or cross-tenant channel id.

### `POST /v1/channel-studio/channels/{channel_id}/art`

Generate a channel profile picture (`800x800`) and YouTube channel banner (`2560x1440` with `1546x423` safe zone) in the channel's style.

Responses: `201` — profile and banner art metadata and download URLs; `404` — unknown or cross-tenant channel id.

### `GET /v1/channel-studio/channels/{channel_id}/art/{kind}`

Download generated channel art (`kind` = `profile` or `banner`).

Responses: `200` — `image/png`; `404` — unknown channel or art not generated yet.

### `POST /v1/channel-studio/channels/{channel_id}/episodes`

Produce one episode inheriting the Channel Brain: writes a 9-stage agent task list, generates a beat-structured script (default 5 beats), renders scene frames, runs style-drift QA with bounded budget-ledgered regeneration, runs a self-review redo of one weakest scene, synthesizes narration + SRT/VTT captions, stitches a verified playable MP4 via `video_studio.render`, and pauses at the human approval gate (`publish_authorized=false`).

Responses: `201` — episode object including `task_list`, `qa_report`, `self_review`, `budget_ledger`, and `render_verify`; `404` — unknown channel id.

### `POST /v1/channel-studio/channels/{channel_id}/batches`

Produce 1–25 episodes from a topic list in one request, all inheriting the channel brain.

Responses: `201` — batch object with created `episodes`; `404` — unknown channel id; `422` — invalid topic count.

### `GET /v1/channel-studio/episodes`

List this tenant's Channel Studio episodes (optional `channel_id` filter).

Responses: `200` — array of episode objects.

### `GET /v1/channel-studio/episodes/{episode_id}`

Fetch one tenant-owned episode with its full task list, QA report, self-review, budget ledger, and packaging.

Responses: `200` — episode object; `404` — unknown or cross-tenant episode id.

### `GET /v1/channel-studio/episodes/{episode_id}/files/{filename}`

Download an episode artifact (`output.mp4`, `captions.srt`, `captions.vtt`, `verify.json`, `qa_report.json`, `scene_01.png`, `thumb_0.png`, etc.).

Responses: `200` — artifact bytes; `404` — unknown or cross-tenant episode or file.

### `POST /v1/channel-studio/episodes/{episode_id}/approve`

Human approval gate before publishing: sets `approval_status="approved"` and `publish_authorized=true`.

Responses: `200` — updated episode; `404` — unknown or cross-tenant episode id.

### `POST /v1/channel-studio/episodes/{episode_id}/reject`

Reject an episode before publishing: sets `approval_status="rejected"` and `publish_authorized=false`.

Responses: `200` — updated episode; `404` — unknown or cross-tenant episode id.

### `POST /v1/channel-studio/episodes/{episode_id}/packaging`

Generate 3 distinct character-consistent thumbnail concepts (`1280x720`), 4 title ideas, phone-size previews (`168x94` and `320x180`), and phone-size legibility scores.

Responses: `201` — packaging bundle with `recommended_thumbnail_index` and per-thumbnail `legibility` scores; `404` — unknown episode id.

### `POST /v1/channel-studio/episodes/{episode_id}/packaging/edit-region`

Apply a region-targeted mask/inpaint edit (`brighten`, `darken`, `saturate`, `glow`, or `inpaint`) to one episode thumbnail while leaving pixels outside the mask untouched, and re-score legibility.

Responses: `200` — edit receipt (`outside_mask_max_diff`, `legibility_before`, `legibility_after`) and updated thumbnail; `404` — unknown episode id; `422` — invalid region or index.

### `POST /v1/channel-studio/thumbnails/legibility`

Score any base64-encoded PNG/JPEG thumbnail at phone sizes (`168x94` and `320x180`) for contrast, text size, and subject prominence.

Responses: `200` — legibility score report (`overall_score`, `passed`, `at_168x94`, `at_320x180`, `issues`); `422` — invalid image payload.

### `GET /v1/channel-studio/batches`

List this tenant's Channel Studio batches (optional `channel_id` filter).

Responses: `200` — array of batch objects.

### `GET /v1/channel-studio/batches/{batch_id}`

Fetch one tenant-owned Channel Studio batch.

Responses: `200` — batch object; `404` — unknown or cross-tenant batch id.

## Colab GPU Compute (owner/internal use only)

Owner-only compute backend for heavy ComfyUI open-model generation and headless Blender Cycles OptiX 3D rendering on the owner's Google Colab GPU (`googlecolab/colab-mcp`). Hard-gated behind `VS_COLAB_ENABLED` (default `false`) and optional `VS_COLAB_OWNER_TENANT_IDS`. Consumer Colab is strictly for owner production/R&D and must never serve paying customers.

### `GET /v1/colab/status`

Report whether `VS_COLAB_ENABLED` is active, owner authorization status, policy notice, default GPU tier, and session hygiene defaults.

Responses: `200` — Colab status object.

### `GET /v1/colab/models`

List verified commercially-licensed open models permitted on Colab (`flux.1-schnell`, `wan-2.1-*`, `wan-2.2-ti2v-5b`, `ltx-video-2b`, `real-esrgan-x4`, `blender-cycles-optix`) with SPDX license metadata and forbidden non-commercial examples.

Responses: `200` — commercial model catalog.

### `GET /v1/colab/usage`

Summarize Colab GPU compute units burned, approximate USD equivalent, job counts by GPU tier, and active undisconnected session count.

Responses: `200` — usage summary.

### `GET /v1/colab/jobs`

List this tenant's Colab GPU compute jobs, newest first.

Responses: `200` — array of Colab job records.

### `GET /v1/colab/jobs/{job_id}`

Fetch one tenant-owned Colab GPU compute job including license receipt and session hygiene status.

Responses: `200` — Colab job record; `404` — unknown or cross-tenant job id.

### `POST /v1/colab/jobs/comfyui-image`

Run a verified commercial open-model ComfyUI image workflow (default `flux.1-schnell`, Apache-2.0) on owner Colab GPU with automatic runtime disconnect/delete after execution.

Responses: `201` — completed job record; `403` — non-owner tenant; `422` — non-commercial or unverified model/node rejected; `503` — `VS_COLAB_ENABLED` is off.

### `POST /v1/colab/jobs/comfyui-video`

Run a verified commercial open-model ComfyUI video workflow (default `wan-2.2-ti2v-5b`, Apache-2.0) on owner Colab GPU with automatic runtime disconnect/delete.

Responses: `201` — completed job record; `403` — non-owner tenant; `422` — non-commercial or unverified model/node rejected; `503` — `VS_COLAB_ENABLED` is off.

### `POST /v1/colab/jobs/blender-render`

Run a reproducible headless Blender Cycles OptiX 3D scene script on owner Colab GPU with staged checkpoints and automatic runtime disconnect/delete.

Responses: `201` — completed job record; `403` — non-owner tenant; `422` — invalid script; `503` — `VS_COLAB_ENABLED` is off.

### `POST /v1/colab/sessions/{session_id}/disconnect`

Manually disconnect and delete a Colab GPU runtime session and mark matching jobs cleaned.

Responses: `200` — disconnect confirmation; `403` — non-owner tenant; `422` — invalid session id; `503` — `VS_COLAB_ENABLED` is off.

### `PUT /v1/intel/format-envelopes/{format_name}`

Declare or update the programmatic and generative cost envelope for one production format (`programmatic_min_usd`, `programmatic_max_usd`, `generative_min_usd`, `generative_max_usd`, optional `preferred_mode`, optional `max_budget_usd`), scoped strictly to the authenticated tenant.

Responses: `200` — `FormatCostEnvelope`; `401` — unauthorized; `422` — invalid format name or inverted cost bounds.

### `GET /v1/intel/format-envelopes`

List all declared format cost envelopes belonging to the authenticated tenant.

Responses: `200` — array of `FormatCostEnvelope`; `401` — unauthorized.

### `GET /v1/intel/format-envelopes/{format_name}`

Inspect one declared format cost envelope belonging to the authenticated tenant.

Responses: `200` — `FormatCostEnvelope`; `401` — unauthorized; `404` — envelope not found or belongs to another tenant; `422` — invalid format name.

### `DELETE /v1/intel/format-envelopes/{format_name}`

Delete one declared format cost envelope belonging to the authenticated tenant.

Responses: `204` — deleted; `401` — unauthorized; `404` — envelope not found or belongs to another tenant; `422` — invalid format name.

### `POST /v1/intel/opportunities/rank`

Score and rank candidate video opportunities using comparable outlier score (`views / median(comparable views)` matched by format, age bucket, and channel scale), competition and seasonality from stored demand series and comparable counts (or the deterministic hash-keyed offline provider when `use_offline_provider: true`), and production suitability against the format's declared cost envelope. Candidates whose format declares no cost envelope are left unranked rather than defaulted. Persists the report under the authenticated tenant for 30 days.

Responses: `201` — `OpportunityReportOut`; `401` — unauthorized; `404` — `channel_id` not found or belongs to another tenant; `422` — invalid request body.

### `GET /v1/intel/opportunities`

List saved opportunity ranking reports for the authenticated tenant (newest first, 30-day retention).

Responses: `200` — array of `OpportunityReportSummary`; `401` — unauthorized.

### `GET /v1/intel/opportunities/{report_id}`

Inspect one saved opportunity ranking report belonging to the authenticated tenant.

Responses: `200` — `OpportunityReportOut`; `401` — unauthorized; `404` — report not found, expired, or belongs to another tenant; `422` — invalid UUID.

### `DELETE /v1/intel/opportunities/{report_id}`

Delete one saved opportunity ranking report belonging to the authenticated tenant.

Responses: `204` — deleted; `401` — unauthorized; `404` — report not found or belongs to another tenant; `422` — invalid UUID.

## Internet clip sourcing & fair-use guardrails

Search official APIs (YouTube CC/standard, Wikimedia Commons, NASA/gov public domain, Internet Archive, stock libraries) and SSRF-guarded web video pages, fetch bounded segments under DRM/blocked-source checks into the tenant media library with full provenance, enforce tenant-configurable transformative-commentary guardrails, process takedowns, and build approval-gated commentary storyboard plans (see `docs/CLIP_SOURCING.md`). Cross-tenant lookups always return `404`.

### `POST /v1/clips/sources/search`

Search configured official APIs first (then optional web video fallback) and return ranked candidate internet video clips with license detection and blocked-source filtering.

Responses: `200` — search results with ranked candidates; `401` — unauthorized; `422` — validation error.

### `POST /v1/clips/sources/fetch`

Fetch a bounded video segment (`start_s`, `end_s`) under SSRF, DRM, and blocked-source checks and register it in the tenant media library with full provenance and SHA-256.

Responses: `201` — `SourcedClipOut`; `401` — unauthorized; `403`/`422` — blocked source, DRM-protected, SSRF violation, or invalid segment bounds.

### `GET /v1/clips/sources`

List sourced internet clips owned by the authenticated tenant (optionally filtered by `platform`, `use_mode`, or `include_taken_down`).

Responses: `200` — list of `SourcedClipOut`; `401` — unauthorized.

### `GET /v1/clips/sources/{clip_id}`

Inspect one tenant-owned sourced clip and its stored provenance metadata.

Responses: `200` — `SourcedClipOut`; `401` — unauthorized; `404` — unknown or cross-tenant clip.

### `POST /v1/clips/sources/takedown`

Record a takedown for a clip ID, URL, domain, or channel/owner, optionally block future sourcing, disable matching sourced clips, and flag affected jobs and publications.

Responses: `201` — `ClipTakedownOut`; `401` — unauthorized; `404` — unknown or cross-tenant clip ID; `422` — validation error.

### `GET /v1/clips/takedowns`

List per-tenant clip takedown records.

Responses: `200` — list of `ClipTakedownOut`; `401` — unauthorized.

### `GET /v1/clips/blocked-sources`

List per-tenant blocked URLs, domains, and channels/owners.

Responses: `200` — list of `ClipBlockedSourceOut`; `401` — unauthorized.

### `POST /v1/clips/blocked-sources`

Add a URL, domain, or channel/owner to the tenant's blocked-sources list.

Responses: `201` — `ClipBlockedSourceOut`; `401` — unauthorized; `422` — validation error.

### `DELETE /v1/clips/blocked-sources/{block_id}`

Remove one blocked-source entry owned by the authenticated tenant.

Responses: `200` — `{"deleted": true, "block_id": "<uuid>"}`; `401` — unauthorized; `404` — unknown or cross-tenant block ID.

### `GET /v1/clips/policy`

Return the authenticated tenant's effective fair-use guardrail policy (`max_excerpt_seconds`, `max_unlicensed_ratio`, `max_source_coverage_ratio`, commentary/attribution requirements, repost/music blocks).

Responses: `200` — `ClipPolicyOut`; `401` — unauthorized.

### `PUT /v1/clips/policy`

Update the authenticated tenant's fair-use guardrail policy and append an immutable audit record (`changed_by`, `reason`, `before`, `after`).

Responses: `200` — updated `ClipPolicyOut`; `401` — unauthorized; `422` — validation error.

### `GET /v1/clips/policy/audit`

List the immutable audit trail of guardrail policy changes for the authenticated tenant.

Responses: `200` — list of `ClipPolicyAuditOut`; `401` — unauthorized.

### `POST /v1/clips/validate`

Dry-run validate a storyboard draft or `RenderSpec v1` payload against the tenant's fair-use guardrails, takedowns, blocked sources, and real-person likeness/voice consent rules, returning RFC 6901 JSON-pointer violations.

Responses: `200` — `ClipGuardrailValidationOut`; `401` — unauthorized; `422` — validation error.

### `POST /v1/clips/plans`

Create an approval-gated clip-sourced commentary storyboard draft (`status: "awaiting_approval"`) from a topic/brief and sourced clips, validated against tenant fair-use guardrails.

Responses: `201` — `ClipPlanOut`; `401` — unauthorized; `422` — validation error.

### `POST /v1/clips/plans/realtime`

Trigger a real-time trend-driven clip-sourced commentary storyboard draft from a saved trend report (`trend_report_id`) or breaking topic.

Responses: `201` — `ClipPlanOut`; `401` — unauthorized; `404` — unknown or cross-tenant trend report; `422` — validation error.

### `GET /v1/clips/plans`

List clip-sourced storyboard drafts owned by the authenticated tenant.

Responses: `200` — list of `ClipPlanOut`; `401` — unauthorized.

### `GET /v1/clips/plans/{plan_id}`

Inspect one clip-sourced storyboard draft, its scenes, validation outcome, and approval status.

Responses: `200` — `ClipPlanOut`; `401` — unauthorized; `404` — unknown or cross-tenant plan.

### `POST /v1/clips/plans/{plan_id}/approve`

Approve a clip-sourced storyboard draft bound to its current `content_hash` (refuses stale hash or guardrail violations with `409`/`422`).

Responses: `200` — approved `ClipPlanOut`; `401` — unauthorized; `404` — unknown or cross-tenant plan; `409` — hash mismatch or already decided.

### `POST /v1/clips/plans/{plan_id}/reject`

Reject a clip-sourced storyboard draft at the human review gate with reviewer notes.

Responses: `200` — rejected `ClipPlanOut`; `401` — unauthorized; `404` — unknown or cross-tenant plan; `409` — already decided.

## Agentic Director

Open-loop frontier-model production mode (`docs/AGENTIC_DIRECTOR.md`) supporting 16:9 long-form (up to 720 s) and 9:16 shorts (up to 90 s) with topic/cutoff gate, pre-narration independent fact-check, canonical storyboard generation, sandboxed HTML5 Canvas motion graphics (never Remotion), swappable commercial-licensed providers, shared EBU R128 loudness & multi-act ducked mix, pixel vision critic, TV-range `yuv420p` `bt709` publish kit, and human approval gate.

### `POST /v1/director/runs`

Start an Agentic Director production run under the tenant's plan USD spend cap and pause at `awaiting_approval` for human review.

Responses: `201` — `DirectorRunOut`; `401` — unauthorized; `402`/`422` — budget or validation error.

### `GET /v1/director/runs`

List Agentic Director production runs owned by the authenticated tenant (optional `status` and `limit` query filters).

Responses: `200` — list of `DirectorRunOut`; `401` — unauthorized.

### `GET /v1/director/runs/{run_id}`

Inspect one Agentic Director run's status, dynamic task list, style frame, spend, and publish-kit artifact manifest.

Responses: `200` — `DirectorRunOut`; `401` — unauthorized; `404` — unknown or cross-tenant run.

### `GET /v1/director/runs/{run_id}/events`

Read append-only live production events for a run as JSON (`?after=<seq>&limit=<n>`) or Server-Sent Events (`?stream=true`).

Responses: `200` — event list or `text/event-stream`; `401` — unauthorized; `404` — unknown or cross-tenant run.

### `GET /v1/director/runs/{run_id}/log`

Fetch the full structured production log (`topic_gate`, `factcheck`, `canonical_storyboard`, `audio_qc`, `vision_passes`, `publish_kit`, `cost_log`, `not_verified`).

Responses: `200` — JSON production log object; `401` — unauthorized; `404` — unknown or cross-tenant run.

### `POST /v1/director/runs/{run_id}/approve`

Record a human review decision (`approve`, `reject`, or `revise` with optional `note` and `revision_instructions`) for a run paused at `awaiting_approval`.

Responses: `200` — updated `DirectorRunOut`; `401` — unauthorized; `404` — unknown or cross-tenant run; `409` — invalid status transition; `422` — validation error.

### `GET /v1/director/runs/{run_id}/files/{filename}`

Download a single publish-kit artifact (`output.mp4`, `thumbnail.png`, `captions.srt`, `SOURCES.md`, `storyboard.json`, etc.) for a tenant-owned run.

Responses: `200` — binary file stream; `401` — unauthorized; `404` — unknown run, cross-tenant run, or missing artifact.
