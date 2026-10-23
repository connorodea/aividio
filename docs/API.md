# Video Studio API

Public reference for a self-hosted Video Studio deployment, derived from the server's
OpenAPI 3.1 schema (API version 0.1.0). Requests and responses are JSON except `/metrics`
(Prometheus text format) and media downloads. Examples use two shell variables:

```bash
BASE=http://localhost:8000   # your deployment's origin
KEY=your-api-key             # an API key issued to you
```

## Authentication

All endpoints except `GET /health` and `GET /v1/media/{token}` require an API key sent
as a Bearer token:

```http
Authorization: Bearer <api-key>
```

A missing, malformed, unknown or revoked key is answered with `401 Unauthorized` and a
body `{"detail": "<reason>"}`; do not retry with the same key. The OpenAPI schema models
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

- Each plan carries a monthly job quota. Every accepted job consumes one unit:
  `POST /v1/jobs` costs 1, and `POST /v1/batches` costs one per topic.
- An exhausted budget makes the creation endpoints answer `429` with the quota reason
  in `detail`. A batch whose remaining budget cannot cover all of its topics is
  rejected as a whole, so a rejected batch never queues a partial set of jobs.
- The quota resets at the start of each billing month. Review recent usage with
  `GET /v1/analytics`; the plan sets both the quota and the rate limits.

## Idempotency

`POST /v1/jobs` accepts an optional `Idempotency-Key` header (string, at most 128
characters), scoped to your API key. Choose a fresh key for each logical job (a UUID
works) and reuse it only for retries of that same request: a replay of a known key
returns the job originally created for it instead of queueing a duplicate. Only
`POST /v1/jobs` honors the header.

## Errors

Every non-2xx response is a JSON object with a single top-level `detail` field.

- **String form**, for operational errors including `401` (bad key) and `429` (rate
  limit or quota): `{"detail": "<message>"}`.
- **List form**, for `422` validation failures. Each item carries `loc` (array
  locating the offending input), `msg` and `type` (strings), optionally `input`
  and `ctx`:

```json
{"detail": [{"loc": ["body", "topic"], "msg": "String should have at least 3 characters",
             "type": "string_too_short", "input": "x"}]}
```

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
| `stage` | string or null | Current pipeline stage while the job runs |
| `progress` | number | Worker-reported progress value |
| `detail` | string or null | Human-readable detail for the current stage |
| `attempts` | integer | Number of processing attempts so far |
| `error` | string or null | Error message once the job has failed |
| `result` | object or null | Result payload once the job has succeeded |
| `created_at` | string (date-time) | When the job was queued |
| `started_at` | string (date-time) or null | When processing began |
| `finished_at` | string (date-time) or null | When the job reached a terminal status |

## Endpoints

### `GET /health`

Unauthenticated liveness probe. Parameters: none.
Responses: `200` — a JSON object.

```bash
curl -s "$BASE/health"
```

### `GET /ready`

Readiness probe (no auth): `200 {"status":"ok","database":"ok","redis":"ok"}` when both dependencies answer,
`503 {"status":"degraded", ...}` naming which one is down. `/health` is liveness only.

When the database is unavailable, every endpoint that needs it returns `503 {"detail":"database unavailable"}`
with `Retry-After: 5`.

### `GET /metrics`

Prometheus text-format exposition. Job counts come from the database, so they include
every worker process. Requires the Bearer key.

Parameters: `Authorization` header (see Authentication).
Responses: `200` — `text/plain` metrics exposition; `422` — validation error.

```bash
curl -s -H "Authorization: Bearer $KEY" "$BASE/metrics"
```

### `POST /v1/jobs`

Queue one video for generation. An accepted job starts with `status` `queued`.

Parameters: `Authorization` header (see Authentication); optional `Idempotency-Key`
header (string, at most 128 characters — see Idempotency).

Request body (`application/json`, required) — `JobCreate`:

| Field | Type | Required | Constraints / default |
|---|---|---|---|
| `topic` | string | yes | 3–500 characters |
| `template` | string | no | Defaults to `"bold"`; a template name from `GET /v1/templates`, or `"auto"` for the tenant's current `GET /v1/recommendations` pick (resolved once, at creation) |

Responses: `202` — `JobOut` for the queued job; `422` — validation error.

```bash
curl -s -X POST "$BASE/v1/jobs" \
  -H "Authorization: Bearer $KEY" \
  -H "Idempotency-Key: $(uuidgen)" \
  -H "Content-Type: application/json" \
  -d '{"topic": "Three ways octopuses escape predators", "template": "bold"}'
```

### `GET /v1/jobs`

List your jobs, newest first.

Parameters: `Authorization` header; query `limit` (integer, 1–100, default 20);
query `before` (ISO 8601 date-time, e.g. `2025-01-15T00:00:00Z`) — only jobs created
before this instant. Page by passing the oldest `created_at` on the current page.

Responses: `200` — array of `JobOut`; `422` — validation error.

```bash
curl -s -H "Authorization: Bearer $KEY" "$BASE/v1/jobs?limit=50"
```

### `GET /v1/analytics`

Aggregate usage over the trailing window.

Parameters: `Authorization` header; query `days` (integer, 1–365, default 30).

Responses: `200` — a JSON object of aggregate counters for the window (its keys are
server-defined); `422` — validation error.

```bash
curl -s -H "Authorization: Bearer $KEY" "$BASE/v1/analytics?days=7"
```

### `GET /v1/account`

The caller's tenant, plan limits and usage in the current billing period (the CLI dashboard shows it as quota
bars). Usage is derived from the jobs table, the same source admission control uses.

Parameters: `Authorization` header.

Responses: `200` — `{"tenant_id", "name", "plan", "limits": {"monthly_render_seconds", "max_concurrent_jobs",
"max_video_seconds"}, "usage": {"period_start", "period_end", "render_seconds_used", "jobs_running"}}`
(dates are ISO `YYYY-MM-DD`; `period_end` is the first day of the next period).

```bash
curl -s -H "Authorization: Bearer $KEY" "$BASE/v1/account"
```

### `GET /v1/templates`

List the templates usable by job and batch creation. Each entry's identifier is what
`template` accepts in `POST /v1/jobs` and `POST /v1/batches`.

Parameters: `Authorization` header.

Responses: `200` — array of template objects; `422` — validation error.

```bash
curl -s -H "Authorization: Bearer $KEY" "$BASE/v1/templates"
```

### `GET /v1/jobs/{job_id}`

Fetch one job.

Parameters: `Authorization` header; path `job_id` (string, uuid).

Responses: `200` — `JobOut`; `422` — validation error (e.g. malformed uuid).

```bash
curl -s -H "Authorization: Bearer $KEY" "$BASE/v1/jobs/$JOB_ID"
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

### `POST /v1/batches`

Queue one job per topic. Workers start at most the plan's concurrency limit at once
(the rest wait in the queue); an exhausted monthly budget rejects the whole batch. Each
topic consumes one unit of the monthly quota.

Parameters: `Authorization` header.

Request body (`application/json`, required) — `BatchCreate`:

| Field | Type | Required | Constraints / default |
|---|---|---|---|
| `name` | string | yes | 1–200 characters |
| `topics` | array of strings | yes | 1–50 items |
| `template` | string | no | Defaults to `"bold"` |

Responses: `202` — `BatchOut`; `422` — validation error.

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
| `caption_style` | `CaptionStyle` or null | no | Whole-track caption-style replacement |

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

Responses: `202` — `JobOut` for the new, queued job; `422` — validation error.

```bash
curl -s -X POST "$BASE/v1/jobs/$JOB_ID/edits" \
  -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{"captions": [{"index": 0, "text": "Octopuses are escape artists"}],
       "caption_style": {"font_size": 72, "y_ratio": 0.8}}'
```

### `POST /v1/jobs/{job_id}/exports`

Re-render a **succeeded** job at another aspect ratio as a new child job. The script, visuals and narration are
reused; visuals are re-cropped and captions keep their style.

Request body:

| field | type | notes |
|---|---|---|
| `preset` | string | `vertical` (1080×1920), `square` (1080×1080) or `landscape` (1920×1080) |

Responses: `202` with the child `JobOut` (`source_job_id` = the parent), `404` (not your job), `409` (parent not
succeeded), `422` (unknown preset), `429` (quota or rate limit).

```bash
curl -X POST localhost:8080/v1/jobs/$JOB_ID/exports -H "Authorization: Bearer $KEY" \
     -H 'Content-Type: application/json' -d '{"preset":"square"}'
```

### `POST /v1/jobs/{job_id}/purge`

Deletes a finished job's files (video, captions, timeline, source media, narration) from the server after the user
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

Links expire after `expires_in` seconds — fetch fresh ones when they do. They carry no
API key, so anyone holding an unexpired link can download the artifact; treat them as
secrets and avoid logging them.

```bash
curl -s -H "Authorization: Bearer $KEY" "$BASE/v1/jobs/$JOB_ID/files"
```

### `POST /v1/billing/checkout`

Start a Stripe Checkout for a paid plan. Body: `{"plan": "pro" | "business"}`. Creates the tenant's Stripe customer
once, resolves the price by lookup key (`vs_pro_monthly`, `vs_business_monthly`) and returns `{"url": ...}` to
redirect the user to. `422` for other plans, `503` when billing is not configured, `502/503` for Stripe errors.

### `POST /v1/billing/portal`

Returns `{"url": ...}` for the Stripe customer portal (manage or cancel). `409` before the first checkout.

### `POST /v1/billing/webhook`

Stripe webhook endpoint (no API key; authenticated by the `Stripe-Signature` header, 5-minute tolerance).
Subscription created/updated (active, trialing) set the tenant's plan from the price lookup key; deleted, canceled,
unpaid or incomplete_expired set it back to `free`; past_due keeps the current plan. `400` on a bad signature.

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
a two-proportion z-test p < 0.05 (`z` and `p` are reported); otherwise `winner` is null with a `reason`.

### `GET /v1/recommendations`

Recommends a default template from this tenant's own A/B experiments. Only experiments with a significant
`winner` add evidence; each adds weight `0.5 ** (age_days / half_life_days)` to its winning template, where age
is measured from the experiment's latest observation. The highest weight wins; ties go to the higher pooled view
rate, then the template id. `confidence` is `none` (no significant experiment; `template` is the default `bold`
and `reason` says why), `low` (total weight <= 1), `medium` (<= 2.5) or `high`. `scores` gives per-template
`win_weight`, `wins`, `tried` (lost a significant experiment), `impressions`, `views`, `experiments` and
`pooled_view_rate`.

Parameters: query `half_life_days` (number, > 0, <= 365, default 30).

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

## End-to-end walkthrough

Create a job, poll it to completion, fetch the signed links, download. Needs `curl`
and `jq`:

```bash
BASE=http://localhost:8000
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
curl -fL -o video.mp4 "$(echo "$LINKS" | jq -r '.files.video')"  # adjust key as needed
```

To iterate on the captions afterwards, `POST /v1/jobs/$JOB_ID/edits` and repeat steps
2–4 with the new job's id.
