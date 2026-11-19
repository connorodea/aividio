# Customer Journeys (`video-studio` / AIVIDIO)

Complete map of customer and operator journeys derived from the repository source code (`src/video_studio/`, `web/app/`, `deploy/server/`, `scripts/`) and automated E2E suites (`origin/test/e2e-journeys:scripts/e2e_journeys.py` and `web/e2e/*.spec.ts`).

## Product Surfaces & Code Notes

- **HTTP REST & GraphQL API** (`src/video_studio/api.py` and included routers): JSON REST under `/v1/*`, unauthenticated probes (`GET /health`, `GET /ready`, `GET /llms.txt`), signed media downloads (`GET /v1/media/{token}`), Prometheus metrics (`GET /metrics` with `VS_METRICS_TOKEN`), Stripe webhook (`POST /v1/billing/webhook`), Fish Audio webhooks (`POST /v1/fish-agent/webhooks/{inbound,events}`), and Strawberry GraphQL (`GET/POST /v1/graphql` in `src/video_studio/graphql_api.py`; note `README.md` still states "GraphQL: Not implemented", whereas `api.py` mounts `_graphql_router` and `docs/API.md` documents it).
- **Web Dashboard** (`web/app/`): Next.js 16 app serving `/login`, `/help`, `/` (Create + Upload tabs), `/library`, `/jobs/[id]`, `/stats`, `/settings`, `/agent`, `/agent/schedules`, `/agent/costs`, `/agent/trace`, `/logout` (`POST`), and `/llms.txt`. Talks to the Python API server-side using cookie `vs_key` (`httpOnly`, `sameSite=strict`, 7-day TTL).
- **Terminal CLI & TUI** (`src/video_studio/cli.py`, `src/video_studio/cli_*.py`, `src/video_studio/menu/`): `video-studio` interactive Textual app (`menu`) plus subcommands for API clients, local rendering, and server administration. Config stored at `~/.config/video-studio/config.json` (mode `0600`) or overridden via `VS_API_URL` and `VS_API_KEY`.
- **Creator Pipeline CLI** (`src/video_studio/creator/cli.py`): `video-studio-creator` local orchestrator connecting watched/manual recordings to `/v1/uploads` + `/v1/studio/*` and a Postiz publishing adapter.
- **MCP Server** (`src/video_studio/mcp_server.py`): `video-studio-mcp` stdio server exposing 34 tools backed by `video_studio.client.Client`.
- **Automated E2E Suites Referenced Below**:
  - `scripts/e2e_journeys.py` (on branch `origin/test/e2e-journeys`, commit `70dec7c`): HTTP API journey runner (`J1`–`J10`). Note: a separate live journey script `scripts/journey.py` and chaos script `scripts/e2e_edge.py` also exist on `main`, and pytest unit/integration suites live under `tests/`, but per specification **GAP** below marks any step not covered by `scripts/e2e_journeys.py` or `web/e2e/*.spec.ts`.
  - `web/e2e/*.spec.ts` (16 Playwright spec files): browser E2E suite against the Next.js dashboard and FastAPI backend.

---

## J01. Tenant & API Key Onboarding (Provisioning, Login, Rotation, Revocation & Isolation)

- **Persona**: Server operator (tenant provisioning and emergency key recovery) and new tenant user / developer (login, key lifecycle, workspace setup).
- **Entry points**:
  - Server CLI: `video-studio create-tenant`, `video-studio create-key`, `video-studio revoke-key`
  - Client CLI: `video-studio login`, `video-studio account`, `video-studio doctor`, `video-studio keys`
  - Web Dashboard: `/login`, `/help`, `/settings` (`#api-key`, `#server`, `#session`)
  - HTTP API: `GET /health`, `GET /ready`, `GET /v1/account`, `GET /v1/keys`, `POST /v1/keys`, `POST /v1/keys/{key_id}/rotate`, `POST /v1/keys/{key_id}/revoke`
- **Numbered steps**:
  1. **Provision tenant (operator)**: Run `docker compose exec api video-studio create-tenant "<name>" [--plan free|pro|business]` (`src/video_studio/cli.py:_create_tenant`). Inserts `Tenant` and hashed `ApiKey` (SHA-256) in Postgres and prints `{"tenant_id": "<uuid>", "api_key": "vs_..."}` once.
  2. **Dashboard login**: Open `/login` (`web/app/login/page.tsx`) or `/help` (`web/app/help/page.tsx` -> "Back to log in"). Submit key -> `POST /api/auth` (`web/app/api/auth/route.ts`) validates format `/^[A-Za-z0-9_-]{8,128}$/`, calls upstream `GET /v1/jobs?limit=1` with `Authorization: Bearer <key>`, sets `vs_key` `httpOnly` cookie (maxAge 7 days), and navigates to `/`.
  3. **CLI login & health check**: Run `video-studio login --url <base_url> [--key <key>]` (`cli.py:_login`), which calls `GET /health` and `GET /v1/jobs?limit=1` before writing `~/.config/video-studio/config.json` (`0600`). Optionally run `video-studio doctor` (`cli_account.py:_doctor`) to verify login, `/health`, server `Date` clock skew (<= 30 s), `/ready`, `/v1/account`, 5-sample median latency (<= 1 s), and `ffmpeg`/`ffprobe` on `PATH`, and `video-studio account [--json]` (`GET /v1/account`).
  4. **Inspect & create additional keys**:
     - API: `GET /v1/keys` returns `[{"id", "created_at", "revoked_at", "active", "current"}]`; `POST /v1/keys` creates a new key (up to `MAX_ACTIVE_KEYS = 20`) and returns `201` with one-time `api_key`.
     - CLI: `video-studio keys list`, `video-studio keys create`.
     - Dashboard: `/settings#api-key` (`ApiKeyField.tsx`) masks the cookie key with `•`, reveals on "Show API key", and copies to clipboard on "Copy key".
  5. **Rotate or revoke keys**:
     - API: `POST /v1/keys/{key_id}/rotate` atomically revokes `key_id` and returns `201` with a new `api_key` (works even on the tenant's sole active key or at the 20-key cap); `POST /v1/keys/{key_id}/revoke[?confirm_self=true]` revokes one key (`200`).
     - CLI: `video-studio keys rotate [--yes]` creates a new key (or calls `/rotate` on `409`), verifies it with `GET /v1/keys`, writes `config.json`, and revokes the old key; `video-studio keys revoke <key_id> [--yes] [--confirm-self]`.
     - Operator emergency CLI: `video-studio revoke-key <key_id>` (bypasses last-key check) and `video-studio create-key <tenant_id>` (bypasses 20-key cap).
  6. **Log out**:
     - Dashboard: `POST /logout` (`web/app/logout/route.ts`, triggered from sidebar "Log out" or `/settings#session` "Log out of this browser") deletes `vs_key` cookie and `303`-redirects to `/login` (key remains active on server).
     - Interactive TUI: `video-studio menu` -> screen `8` (Account & settings) -> **Log out** removes key from `config.json`. (No standalone `video-studio logout` CLI subcommand exists.)
- **Success signal**:
  - `GET /v1/account` returns `200` with `tenant_id`, `name`, `plan`, `limits`, and `usage`.
  - Dashboard lands on `/` showing plan badge and workspace; `/settings` shows `Status: Online` and masked API key.
  - Cross-tenant requests for another tenant's job/upload/channel/preset/commission/agent conversation return `404`.
- **Failure modes & product reporting**:
  - Missing/malformed/revoked Bearer token -> API `401 {"detail": "missing bearer token" | "invalid API key"}` (`WWW-Authenticate: Bearer`).
  - Dashboard `/login`: format mismatch -> `400 {"error": "invalid API key"}` (UI alert + hint *"That does not look like a key..."*); upstream `401` -> `401 {"error": "API key not recognised"}` (UI alert + hint *"Check that you pasted the whole key..."*); network failure -> `502 {"error": "API unreachable"}`.
  - CLI/TUI `401` -> `login failed: ...` (exit 1) or TUI red toast `Not authorized (401): … Check the API key on the Account screen.`
  - Key lifecycle conflicts -> `POST /v1/keys` at 20 active keys returns `409 {"detail": "20 active keys already; revoke one before creating another"}`; `POST /v1/keys/{id}/revoke` on current key without `?confirm_self=true` returns `409`, on last active key returns `409 {"detail": "cannot revoke the tenant's last active key; create another key first"}`; `POST /v1/keys/{id}/rotate` on already-revoked key returns `409`; CLI `keys rotate` with `VS_API_KEY` env var set exits `1` refusing to overwrite shadowed config.
- **Automated coverage**:
  - `scripts/e2e_journeys.py`: `J1 onboarding` (`health`, `account`, `templates list`, `voices list`, `keys list`, `no key -> 401`, `bad key -> 401`); `J6 isolation` (`other tenant cannot read job` -> `404`, `other tenant list is its own`).
  - `web/e2e/dashboard.spec.ts`: `redirects to /login when logged out`, `wrong API key shows the alert 'API key not recognised'`, `login lands on the dashboard with the Jobs heading`, `logout returns to /login and closes the session`, `settings masks the API key, reveals and copies it, and shows server health`, `login help link explains API keys and leads back`.
  - **GAP**: Key creation (`POST /v1/keys`), rotation (`POST /v1/keys/{id}/rotate`), and revocation (`POST /v1/keys/{id}/revoke` including `confirm_self` and last-key `409` guards) have no coverage in `scripts/e2e_journeys.py` or `web/e2e/*.spec.ts`. CLI `login`, `doctor`, and `keys` subcommands have no E2E coverage in those suites.

---

## J02. Topic to Video (Single Render, Batches, A/B Experiments, Styles Catalog & GraphQL)

- **Persona**: Content creator, marketer, or API integrator generating 9:16 narrated, captioned shorts from topics.
- **Entry points**:
  - HTTP API: `POST /v1/jobs`, `GET /v1/jobs`, `GET /v1/jobs/{job_id}[?wait_s=0..30]`, `POST /v1/jobs/{job_id}/cancel`, `GET /v1/jobs/{job_id}/files`, `GET /v1/media/{token}`, `POST /v1/batches`, `GET /v1/batches/{batch_id}`, `POST /v1/experiments`, `POST /v1/experiments/{experiment_id}/observations`, `GET /v1/experiments/{experiment_id}`, `GET /v1/recommendations`, `GET /v1/templates`, `GET /v1/transitions`, `GET /v1/visuals`, `GET /v1/voices`, `GET /v1/voices/{voice_id}/preview`, `GET /v1/caption-styles`, `GET /v1/caption-styles/{style_id}/preview.png`, `GET/POST/DELETE /v1/caption-fonts`, `GET /v1/catalog/{models,types,types/{id}}`, `POST /v1/catalog/types/{id}/make-like`, `GET/POST /v1/graphql`
  - Web Dashboard: `/` (`CreateForm.tsx` in "From a topic" mode), `/jobs/[id]` (`JobDetail.tsx`), `/library` (`LibraryGrid.tsx`), `/stats` (`stats/page.tsx`)
  - CLI: `video-studio make`, `watch`, `show`, `jobs`, `cancel`, `batch`, `experiment`, `recommend`, `templates`, `transitions`, `voices`, `visuals`, `caption-styles`, `fonts`, `styles`, `render` (local no-API), `demo`, `menu` (screens 1–8)
- **Numbered steps**:
  1. **Browse options (optional)**:
     - Fetch templates (`GET /v1/templates`), transitions (`GET /v1/transitions`), visuals (`GET /v1/visuals` -> `ai` vs `stock`), voices (`GET /v1/voices`, `GET /v1/voices/{id}/preview`), caption styles (`GET /v1/caption-styles`, `GET /v1/caption-styles/{id}/preview.png`), custom fonts (`GET /v1/caption-fonts`, upload TTF/OTF via `POST /v1/caption-fonts?filename=...&license_attestation=...`), A/B template recommendation (`GET /v1/recommendations`), or style catalog (`GET /v1/catalog/types`, `POST /v1/catalog/types/{id}/make-like`).
  2. **Submit topic job**:
     - API: `POST /v1/jobs` (optional `Idempotency-Key` header, <= 128 chars) with JSON `{"topic": "<3..500 chars>", "template": "bold"|"auto"|..., "voice"?, "speed"?: 0.7..1.3, "visuals"?: "ai"|"stock", "transition"?, "effects"?: true|false, "caption_style"?, "caption_font"?, "caption_emoji"?}`.
     - Dashboard: On `/`, keep radio `"From a topic"`, fill `"What's your video about?"`, pick look (`template-*`), transition/effects, caption style/font, visuals, narrator voice/speed, and click `"Generate video"` (`POST /api/jobs` -> `router.push('/jobs/' + id)`).
     - CLI: `video-studio make "<topic>" [--template ...] [--voice ...] [--speed ...] [--visuals ai|stock] [--transition ...] [--no-effects] [--caption-style ...] [--caption-font ...] [--open]`.
  3. **Queue & worker execution**:
     - Default one-shot pipeline stages: `research` (for medical/peptide topics when `VS_SCRIPT_PROVIDER=openrouter` and `VS_RESEARCH=auto`) -> `script` -> `media` -> `narration` -> `timeline` -> `render`.
     - Optional gated pipeline (`VS_PIPELINE=director`, skipped if `caption_style` is set): `brief` -> `research` -> `angle` -> `outline` -> `script` -> `critic` -> `verify` -> `shots` -> `assets` -> `vision` -> `voice` -> `timing` -> `assembly` -> `final_qa` -> `publish` (capped by `VS_DIRECTOR_MAX_USD_PER_JOB`).
  4. **Poll / watch / cancel**:
     - API: `GET /v1/jobs/{job_id}` (or `?wait_s=25` long-poll up to 30 s, bounded to 4 concurrent waiters in `api.py:_WAITERS`), or GraphQL `{ jobs(limit: 3) { id status } }`. Cancel unfinished job via `POST /v1/jobs/{job_id}/cancel` (or GraphQL `cancelJob`).
     - Dashboard: `/jobs/[id]` polls `/api/jobs/${id}` every 2 s while `queued` or `running`, updates `Progress` bar and `StageTimeline`, and exposes `"Cancel job"`.
     - CLI: `video-studio watch <job_id> [--download]` or `video-studio cancel <job_id>`.
  5. **Fetch signed bundle & play/download**:
     - API: `GET /v1/jobs/{job_id}/files` returns `{"expires_in": <ttl_s>, "files": {"output.mp4": ".../v1/media/<token>", "captions.srt": ..., "timeline.json": ..., "metadata.json": ..., "cover.jpg": ...}}` (plus `research.json`, `verification.json`, `description.txt` on researched medical jobs). `GET /v1/media/{token}` streams the artifact without a Bearer header.
     - Dashboard: `/jobs/[id]` renders `<video controls src={output.mp4}>`, `"Download MP4"`, and download links for `captions.srt`, `timeline.json`, `metadata.json`, and `cover.jpg`.
     - CLI: `make` / `show <job_id>` downloads all bundle files to `videos/<id8>-<slug>/`, renders Rich summary table, timeline strip, audio waveform, and `contact_sheet.png` storyboard.
  6. **Bulk batches & A/B template experiments (optional variants)**:
     - Batches: `POST /v1/batches` (`{"name", "topics": [1..50], "template", "voice"?, "speed"?, "visuals"?}`) queues past `max_concurrent_jobs` up to `10 * max_concurrent_jobs`; poll `GET /v1/batches/{batch_id}` (`video-studio batch <file>`, TUI screen `5`).
     - Experiments: `POST /v1/experiments` (`{"topic", "templates": [2..4]}`) creates variants `A`–`D`; record metrics via `POST /v1/experiments/{id}/observations` (`impressions`, `views <= impressions`, `watch_seconds`, `likes`); `GET /v1/experiments/{id}` declares a `winner` when all variants have `>= 100` impressions and two-proportion z-test `p < 0.05`, feeding `GET /v1/recommendations` and `template: "auto"` (`video-studio experiment create|record|show`, `video-studio recommend`, TUI screen `6`).
- **Success signal**:
  - `POST /v1/jobs` returns `202` `JobOut` (`status: "queued"`); terminal `GET /v1/jobs/{id}` has `status: "succeeded"`, `progress: 1.0`, `result` with `duration_ms`, `width: 1080`, `height: 1920`, `scenes`, `captions`, `visuals`.
  - Downloaded `output.mp4` decodes cleanly with `h264` 1080×1920 video stream and `aac` audio stream; `captions.srt` is non-empty.
- **Failure modes & product reporting**:
  - Validation (`topic` < 3 or > 500 chars, unknown `template`/`transition`/`caption_style`, pack transition with `effects: false`, `caption_emoji` without `caption_style`, unknown voice or any voice on an `espeak` server) -> `422` list of `{loc, msg, type}` (never echoing submitted values). Dashboard `CreateForm` blocks `< 3` chars client-side and formats API errors in `<Notice title="Video not created">`.
  - Idempotency conflict (reusing `Idempotency-Key` with changed topic, template, script, voice, speed, visuals, transition, effects, caption options, channel, preset, brand kit, or webhook_url) -> `409 {"detail": "idempotency key reused with ..."}`.
  - Cancel already-finished job or fetch files before `succeeded` -> `409`. Forged/expired media token -> `403`.
  - Storage unwritable -> `503 {"detail": "storage unavailable"}` (`Retry-After: 30`); Redis enqueue failure -> marks job `failed` (`"could not enqueue job"`) and returns `503 {"detail": "job queue unavailable"}`.
  - Worker pipeline failure -> `JobOut.status = "failed"`, `JobOut.error` populated; Dashboard `/jobs/[id]` `describeFailure()` maps quota, cost cap, quality gate, Voicebox, timeout/worker loss, or readable API refusal to specific titles, advice, and retry buttons (`"Generate again"` preserving `script`, `voice`, `speed`, or `"Make it from the topic"`).
  - Degraded fallbacks (no FilmFusion effects pack on server, or `visuals: "ai"` without Replicate/fal key) -> job still succeeds and appends human-readable strings to `result.warnings`.
- **Automated coverage**:
  - `scripts/e2e_journeys.py`: `J2 topic->video` (`create job`, `reaches succeeded`, `files listed`, `download + ffprobe 1080x1920 h264`); `J4 bad input` (`too-short topic -> 422`, `empty body -> 422`, `too-long topic -> 422`); `J5 lifecycle` (`idempotent replay returns same job`, `same key, different body -> 409`, `cancel`, `list jobs`).
  - `web/e2e/dashboard.spec.ts`: `a created job completes and serves its artifacts`, `inputs are labelled and progress is announced as a progressbar`, `template picker sends the chosen template`, `stats page shows usage`, `form preselects and labels the recommended template`, `library shows a card grid that filters by status and opens a job`, `create form offers installed voices with a playable preview` (skipped on `espeak`), `create form offers caption styles with preview stills`, `an unknown or malformed job link answers 404 on first load`, `mobile menu opens the sidebar as a drawer`, `theme toggle switches to dark...`.
  - `web/e2e/mobile-navigation.spec.ts`: mobile drawer focus trap and scroll.
  - **GAP**: Batches (`POST /v1/batches`), A/B experiments (`POST /v1/experiments` + `/observations`), custom font upload (`POST /v1/caption-fonts`), catalog endpoints (`/v1/catalog/*`), GraphQL (`/v1/graphql`), and Director pipeline (`VS_PIPELINE=director`) are not covered in `scripts/e2e_journeys.py` or `web/e2e/*.spec.ts` (note: `scripts/journey.py` covers batches and experiments when run manually). Note also a minor assertion bug in `web/e2e/dashboard.spec.ts:60` (`getByRole("heading", { name: "Jobs" })` vs `"Recent jobs"` in `web/app/(app)/page.tsx:150` — verify when running Playwright).

---

## J03. Own Script to Video & Script Drafts (`script` Markup & `/v1/drafts`)

- **Persona**: Creator or copywriter who writes exact narration copy with scene/pause markup, or generates an editable draft before spending render quota.
- **Entry points**:
  - HTTP API: `POST /v1/jobs` (with `script`), `POST /v1/drafts`, `GET /v1/drafts`, `GET /v1/drafts/{draft_id}`, `PATCH /v1/drafts/{draft_id}`, `DELETE /v1/drafts/{draft_id}`, `POST /v1/drafts/{draft_id}/render`
  - Web Dashboard: `/` (`CreateForm.tsx`: `"My own script"` radio toggle, `"Script style"` select + `"Write the script first"` button) -> `/jobs/[id]`
  - CLI: `video-studio make "<title>" --script-file <path>`, `video-studio drafts create|list|show|edit|render|delete`
- **Numbered steps**:
  1. **Path A — Direct own script**:
     - Compose script (20–5000 chars, <= 40 narration lines) with optional markup (`src/video_studio/script_text.py`): blank lines split scenes; `[visual note]` sets stock search / AI image prompt (never spoken/captioned, <= 200 chars); `<break 1s>` / `<break 500ms>` inserts silence (> 0, <= 5 s).
     - Submit via `POST /v1/jobs` (`{"topic": "<title>", "script": "<markup>"}`), CLI `video-studio make "<title>" --script-file script.txt`, or Dashboard `/` -> `"My own script"` -> fill `"Title"` + `"Script"` -> `"Generate video"`.
     - Worker skips `research` and `director` stages and narrates the script verbatim.
  2. **Path B — Draft first, edit, then render (no render quota charged until render)**:
     - Create draft: `POST /v1/drafts` (`{"topic": "...", "style"?: "listicle"|"story"|"how-to"|"news"|"motivational"}` or `{"topic": "...", "script": "..."}`), CLI `video-studio drafts create "<topic>" [--style ... | --script-file ...]`, or Dashboard `/` -> choose `"Script style"` -> click `"Write the script first"` (`POST /api/drafts`, switches UI to `"My own script"` with `draft-notice`).
     - Review & edit: `GET /v1/drafts`, `GET /v1/drafts/{draft_id}`, `PATCH /v1/drafts/{draft_id}` (`{"title"?, "script"?}`); CLI `video-studio drafts list|show|edit`.
     - Render draft: `POST /v1/drafts/{draft_id}/render` (optional `template`, `transition`, `effects`, `voice`, `speed`, `visuals`, `caption_style`, `caption_font`, `caption_emoji`); CLI `video-studio drafts render <draft_id> [--watch]`; Dashboard `"Generate video"` calls `PATCH /api/drafts/${id}` then `POST /api/drafts/${id}/render`.
     - Optional cleanup: `DELETE /v1/drafts/{draft_id}` (`204`; rendered job remains).
- **Success signal**:
  - Direct script: `POST /v1/jobs` -> `202` with `options.script` echoed; `/jobs/[id]` stage timeline lists `"Your script"` (omitting `"Research"`); finished MP4 speaks the exact words with `[notes]` stripped and `<break>` pauses applied.
  - Drafts: `POST /v1/drafts` -> `201` `DraftOut` (`job_id: null`); `POST /v1/drafts/{id}/render` -> `202` `JobOut` and sets `DraftOut.job_id`.
- **Failure modes & product reporting**:
  - Script < 20 chars, > 5000 chars, > 40 lines, unclosed `[` / empty `[]`, invalid `<break>` unit or > 5 s, or scene with no spoken words -> `422` naming the scene (CLI `read_script_file` rejects locally before HTTP; Dashboard blocks `< 20` chars client-side with alert `"Write at least 20 characters of script..."`).
  - Unresearched medical script/draft (when `VS_RESEARCH != "off"`):
    - `POST /v1/drafts` and `PATCH /v1/drafts/{id}` refuse immediately with `422`.
    - `POST /v1/jobs` with `script`: job fails in worker (`status: "failed"`, `error` states medical scripts are not fact-checked without naming the sensitive term in UI summary); Dashboard `/jobs/[id]` displays `"Your script was refused"` and `"Make it from the topic"` (`retry(true)` drops `script` and queues a researched topic job).
  - Editing or re-rendering a draft that already has an active or succeeded job -> `409`. Exceeding 500 drafts per tenant -> `429`. Script LLM failure on `POST /v1/drafts` -> `503`.
- **Automated coverage**:
  - `scripts/e2e_journeys.py`: `J3 own script` (`create`, `succeeds`); `J4 bad input` (`unsafe medical script is refused with a reason`).
  - `web/e2e/create-flow.spec.ts`: `own script → look → voice → render, then the result plays and can be deleted`, `a refused script says why and offers the fix`, `too-short script is stopped before it reaches the API`.
  - `web/e2e/draft.spec.ts`: `write a draft, edit it, render it`.
  - **GAP**: Draft list/delete (`GET /v1/drafts`, `DELETE /v1/drafts/{id}`), `409` conflict when editing/rendering an already-rendered draft, and malformed `[note]`/`<break>` markup `422` refusals have no coverage in `scripts/e2e_journeys.py` or `web/e2e/*.spec.ts`.

---

## J04. Caption an Uploaded Video (Resumable Upload, Auto-Cut, Cap Recording & B-Roll Assets)

- **Persona**: Talking-head creator uploading recorded footage (or screen/camera recordings via Cap) to cut silences/fillers, punch-in zoom, add a hook title, match B-roll, and burn animated captions in 9:16.
- **Entry points**:
  - HTTP API: `POST /v1/uploads`, `PATCH /v1/uploads/{upload_id}`, `POST /v1/uploads/{upload_id}/complete`, `GET /v1/uploads`, `GET /v1/uploads/{upload_id}`, `DELETE /v1/uploads/{upload_id}`, `POST /v1/jobs` (with `source_upload_id` + `captions`), `POST /v1/assets`, `GET /v1/assets`, `DELETE /v1/assets/{name}`
  - Web Dashboard: `/` -> tab `"Caption my video"` (`UploadForm.tsx`) -> `/jobs/[id]`
  - CLI: `video-studio caption <video> [--local]`, `video-studio uploads list|add|delete`, `video-studio record` / `video-studio record import <file>`, `video-studio assets list|upload|delete`
- **Numbered steps**:
  1. **Optional — Capture via Cap or upload B-roll**:
     - Record with Cap (`src/video_studio/cli_record.py`): `video-studio record [--no-screen] [--screen ...] [--camera ...] [--mic ...]` runs 3 s countdown, invokes external `cap` binary to save `.cap` in `~/Movies/Cap`, exports `.mp4`, and uploads via `/v1/uploads` (`video-studio record import <file>` imports an existing `.cap`/`.mp4`/`.mov`/`.m4v`).
     - B-roll library (`src/video_studio/asset_api.py`): `POST /v1/assets?filename=clip.mp4&tags=a,b&license=...&author=...` (raw bytes, <= 500 MiB, <= 200 clips/tenant) or `video-studio assets upload <file>`.
  2. **Create resumable upload session**:
     - `POST /v1/uploads` with `{"filename": "talk.mp4", "size_bytes": <int>, "content_type": "video/mp4"}` -> `201` `UploadOut` (`kind: "video"`, `status: "pending"`, `chunk_size: 4194304`, `max_bytes`, `max_duration_s`).
  3. **Stream chunks (resumable)**:
     - `PATCH /v1/uploads/{upload_id}` with header `Upload-Offset: <received_bytes>` and raw binary body (<= 4 MiB per chunk). On dropped connection, `GET /v1/uploads/{upload_id}` (or `409` `Upload-Offset` response header) gives exact resume offset.
  4. **Complete & validate media**:
     - `POST /v1/uploads/{upload_id}/complete` sniffs container magic bytes (MP4/MOV or Matroska/WebM) and runs sandboxed `ffprobe` (`protocol_whitelist=file`, 30 s timeout): verifies supported video codec (`h264`, `hevc`, `vp8`, `vp9`, `av1`, `mpeg4`, `prores`), audio stream present, dimensions 16–4096 px, duration 1 s to plan `max_upload_seconds`, and stream duration consistent with container header -> `200` `UploadOut` (`status: "ready"`, `duration_ms`, `width`, `height`).
  5. **Queue captioning job**:
     - API: `POST /v1/jobs` with `{"source_upload_id": "<uuid>", "captions": {"style": "pop"|"highlight"|..., "remove_silences": true, "silence_threshold_ms": 400, "silence_pace"?: "natural"|"fast"|"extra_fast", "remove_fillers": true, "zoom": true, "zoom_style"?: "smooth"|..., "hook_title": true, "hook_text"?: "...", "hook_template"?: "card"|..., "language"?: "en"}}`.
     - Dashboard: `/` -> `"Caption my video"` -> drop/select file -> wait for `"Ready · M:SS · W×H"` -> choose caption style + checkboxes (`Remove pauses and filler words`, `Auto zoom`, `Hook title`) -> click `"Make my short"`.
     - CLI: `video-studio caption talk.mp4 [--style ...] [--hook ...] [--silence-pace ...] [--open]` (or `--local` to run `run_caption_pipeline` in-process without the API).
  6. **Worker execution & result**:
     - Stages: `upload` -> `transcribe` (faster-whisper) -> `cut` (EDL trimming silences/fillers and clamping output to plan `max_video_seconds`) -> `captions` -> `render`.
     - `JobOut.result` includes `kind: "upload"`, `style`, `language`, `source_duration_ms`, `removed_ms`, `cuts`, `zooms`, `hook`.
- **Success signal**:
  - `UploadOut.status == "ready"`; `JobOut.status == "succeeded"`; `/jobs/[id]` renders 1080×1920 MP4 with `duration_ms <= source_duration_ms` and downloadable `output.mp4`, `captions.srt`, `timeline.json`, `metadata.json`, `cover.jpg`.
- **Failure modes & product reporting**:
  - Unsupported extension -> `415` on `POST /v1/uploads` (Dashboard rejects client-side: `"This file type is not supported. Upload .mp4, .mov, .m4v, .webm, .mkv."`).
  - File exceeds `max_upload_bytes` or total tenant uploads exceed `max_upload_storage_bytes` -> `413` with plan cap reason (Dashboard checks `max_upload_bytes` client-side before upload).
  - > 5 concurrent pending uploads -> `429`. Wrong `Upload-Offset` -> `409` with `Upload-Offset` header.
  - Non-video payload (e.g. text/M3U), missing audio stream, corrupt video, or duration > `max_upload_seconds` -> `POST .../complete` deletes file and returns `422` (`UploadOut.status = "rejected"`; Dashboard shows `<Notice title="Video not accepted">` with exact reason).
  - Audio upload passed as `source_upload_id` -> `422` (`"this upload is audio; pass it as voiceover_upload_id with a topic"`). Mixing topic-only fields (`script`, `voice`, `speed`, `visuals`, `channel_id`, `preset_id`) with `source_upload_id` -> `422`.
  - Cold Whisper model download > 15 min -> job fails with `"the speech model is still downloading; try again in a few minutes"`.
  - Cap missing on `video-studio record` -> prints install URL `https://cap.so/download` and exits `1`.
- **Automated coverage**:
  - `scripts/e2e_journeys.py`: `J9 upload->captions` (`create upload`, `send bytes`, `complete (sniff+ffprobe)`, `caption job created`, `caption job finishes`).
  - `web/e2e/upload.spec.ts`: `the topic form is still the default tab`, `upload tab shows plan limits, styles with previews and labelled controls`, `a file that is not a video is refused with a reason`, `upload a video, pick a style, and get a captioned 9:16 short`.
  - **GAP**: Chunked upload resume after offset mismatch (`409` + `Upload-Offset`), `GET/DELETE /v1/uploads`, B-roll asset library (`POST/GET/DELETE /v1/assets`), and `video-studio record` have no coverage in `scripts/e2e_journeys.py` or `web/e2e/*.spec.ts`.

---

## J05. Voiceover Upload & Bring-Your-Own Voicebox Voices

- **Persona**: Creator narrating videos with their own recorded `.wav`/`.mp3`/`.m4a` audio or cloned/custom voices hosted on a personal Voicebox instance (either local loopback or public HTTPS).
- **Entry points**:
  - HTTP API: `POST /v1/uploads` (`kind: "audio"`), `PATCH /v1/uploads/{id}`, `POST /v1/uploads/{id}/complete`, `POST /v1/scripts`, `POST /v1/jobs` (`voiceover_upload_id` or `voice: "voicebox:<id>"`), `GET/PUT/DELETE /v1/integrations/voicebox`, `POST /v1/integrations/voicebox/test`, `GET /v1/voices`, `GET /v1/voices/{voice_id}/preview`
  - Web Dashboard: `/settings#integrations` (`VoiceboxModes.tsx`, `LocalVoiceboxSettings.tsx`, `VoiceboxSettings.tsx`) and `/` (`CreateForm.tsx` voice picker + relay progress panel)
  - CLI: `video-studio make "<topic>" --voiceover <file>`, `video-studio uploads add <audio_file>`
- **Numbered steps**:
  1. **Variant A — Direct recorded voiceover upload (API / CLI)**:
     - Upload `.wav`, `.mp3`, or `.m4a` via `POST /v1/uploads` (`kind: "audio"`, <= 150 MB, duration <= `min(max_upload_seconds, max_video_seconds)`) -> `PATCH` chunks -> `POST /v1/uploads/{id}/complete` (validates RIFF/WAVE, ID3/MPEG, or M4A `ftyp`, 8–192 kHz, 1–8 channels, no video stream).
     - Queue job via `POST /v1/jobs` with `{"topic": "<title>", "voiceover_upload_id": "<uuid>", "template"?: ...}` (or `video-studio make "<topic>" --voiceover take.mp3`).
     - Worker normalizes audio to -16 LUFS mono WAV, transcribes word timings with Whisper (`words.json`), splits sentences into scenes, fetches visuals per sentence, and renders captions timed to spoken words.
  2. **Variant B — Voicebox Mode 1: "On this computer" browser relay (Dashboard)**:
     - Start local Voicebox on `127.0.0.1:17493` with `VOICEBOX_CORS_ORIGINS=<dashboard_origin>`.
     - In `/settings#integrations` -> tab `"On this computer"`, enter `http://127.0.0.1:17493` -> click `"Save and test"` (browser fetches `/health` and `/profiles` directly; URL saved in `localStorage["vs.voicebox.local"]`, never sent to Video Studio API).
     - On `/`, select `local:<profile_id>` under `"On this computer"` (`#speed` slider disables) and click `"Generate video"`.
     - Browser runs 4-step relay (`relayJob` in `CreateForm.tsx`): (1) `POST /api/scripts` (`POST /v1/scripts`) to write/strip script -> (2) browser calls local Voicebox `POST /generate`, polls `GET /history/{id}`, downloads `GET /audio/{id}` -> (3) uploads audio via `/api/uploads` -> (4) starts job via `POST /api/jobs` with `voiceover_upload_id`.
  3. **Variant C — Voicebox Mode 2: "On a server (https)" (Dashboard / API / CLI)**:
     - Expose Voicebox on a public HTTPS hostname.
     - Save connection via `PUT /v1/integrations/voicebox` (`{"base_url": "https://...", "token"?: "..."}`, sealed with AES-256-GCM via `VS_SIGNING_SECRET`) and verify with `POST /v1/integrations/voicebox/test` (`{"ok": true, "profiles": N}`).
     - `GET /v1/voices` appends `voicebox:<profile_id>` entries; `POST /v1/jobs` with `"voice": "voicebox:<profile_id>"` narrates each sentence from the worker through SSRF-guarded `netguard` (public IP pinning, <= 3 redirects).
- **Success signal**:
  - Variant A & B: `JobOut.status == "succeeded"`, `JobOut.options.voiceover_upload_id` set, `narration.json` records `engine: "voiceover"`.
  - Variant C: `POST /v1/integrations/voicebox/test` returns `200 {"ok": true, ...}`, `GET /v1/voices` includes `provider: "voicebox"`, `GET /v1/voices/voicebox:<id>/preview` returns `200 audio/wav`.
- **Failure modes & product reporting**:
  - Combining `voiceover_upload_id` with `source_upload_id`, `script`, `voice`, or `speed` -> `422`.
  - Voiceover duration + template `tail_ms` > plan `max_video_seconds`, video file passed as voiceover, or server missing `asr` extra -> `422`. Upload not `ready` -> `409`; another tenant's upload -> `404`.
  - Medical topic/script in `POST /v1/scripts` or voiceover transcript (when `VS_RESEARCH != "off"`) -> `422` on `/v1/scripts` (relay stops at step 1 `relay-step-script` with `data-state="failed"`) or worker fails job with reason.
  - Mode 1 browser relay errors: `data-kind="cors"` (*"Blocked by CORS"* + exact `VOICEBOX_CORS_ORIGINS=...`), `unreachable`, `bad_response`, `invalid_url`.
  - Mode 2 HTTPS Voicebox errors: `http://` or private/loopback IP on `PUT /v1/integrations/voicebox` -> `422`; unreachable Voicebox on `POST .../test` -> `200 {"ok": false, "host", "error", "retryable"}`; unreachable during `GET /v1/voices` -> returns Kokoro voices + `X-Voicebox-Error` header (`voicebox-unreachable` warning in UI); Voicebox failure during job -> job fails without silently switching voices.
- **Automated coverage**:
  - `web/e2e/voicebox-local.spec.ts`: `settings: the address is kept in the browser and never sent to the API`, `settings: CORS blocked, unreachable and not-Voicebox each say what failed`, `create: a medical topic stops at the script step with the reason`, `create: the whole relay with the fake Voicebox ends in a finished video` (plus optional real Voicebox test behind `E2E_LOCAL_VOICEBOX_URL`).
  - `web/e2e/voicebox.spec.ts`: `refuses an http URL with a clear reason`, `refuses a private address`, `an unreachable Voicebox saves, then the test says why it failed` (plus optional live tunnel test behind `E2E_VOICEBOX_URL`).
  - **GAP**: Direct API/CLI voiceover upload (`POST /v1/uploads` audio + `POST /v1/jobs` `voiceover_upload_id` in `scripts/e2e_journeys.py` and `video-studio make --voiceover`) has no coverage in `scripts/e2e_journeys.py`. Mode 2 Voicebox full job render (`POST /v1/jobs` with `voice: "voicebox:..."`) is not covered without external `E2E_VOICEBOX_URL`.

---

## J06. Post-Render Edits, Aspect-Ratio Exports & Caption Translations

- **Persona**: Creator iterating on a finished video: fixing caption text/timing/colors, re-cropping into `1:1` or `16:9`, or re-rendering burned-in subtitles in another language.
- **Entry points**:
  - HTTP API: `POST /v1/jobs/{job_id}/edits`, `POST /v1/jobs/{job_id}/exports`, `POST /v1/jobs/{job_id}/translations`
  - Web Dashboard: `/jobs/[id]` (`CaptionEditor.tsx`, `ExportButtons.tsx`, `TranslateCaptions.tsx`)
  - CLI: `video-studio export <job_id> --preset vertical|square|landscape`, `video-studio menu` (Job View keys `e` for caption editor and export buttons; no standalone CLI subcommand exists for `edits` or `translations`)
- **Numbered steps**:
  1. **Edit captions (generated videos only)**:
     - API: `POST /v1/jobs/{job_id}/edits` with `{"captions": [{"index": 0, "text"?: "...", "start_ms"?: ..., "duration_ms"?: ...}], "caption_style"?: {...}}` -> hardlinks parent `script.json`, `media/`, `audio/`, `metadata.json` into a new child job (`source_job_id = parent.id`) and re-renders (`202`).
     - Dashboard: On `/jobs/[id]`, modify caption inputs in `"Edit captions"` (`CaptionEditor.tsx`) -> click `"Re-render with edits"` -> navigates to `/jobs/<child_id>`.
  2. **Export another aspect ratio (generated videos only)**:
     - API: `POST /v1/jobs/{job_id}/exports` with `{"preset": "vertical" | "square" | "landscape"}` (`1080×1920`, `1080×1080`, `1920×1080`) -> `202` child `JobOut`.
     - Dashboard: On `/jobs/[id]`, click `"Square 1:1"` or `"Landscape 16:9"` in `ExportButtons.tsx` -> navigates to `/jobs/<child_id>`.
     - CLI: `video-studio export <job_id> --preset square [--open]`.
  3. **Translate burned-in captions (generated AND uploaded videos)**:
     - API: `POST /v1/jobs/{job_id}/translations` with `{"language": "<one of 19 ISO codes: cs da de el en es fi fr hu it nl no pl pt ro ru sv tr uk>", "captions"?: ["..."], "hook"?: "..."}` -> translates lines via caller's `captions` list or configured LLM (`translate_lines`), queues child job (`202`) with `options.caption_language` and `result.caption_language` (audio stays in original language).
     - Dashboard: On `/jobs/[id]`, pick target language in `"Translate the captions"` (`TranslateCaptions.tsx`) and click `"Translate"` -> navigates to `/jobs/<child_id>`.
- **Success signal**:
  - Child `JobOut` (`202`) has `source_job_id` set to parent UUID and reaches `status: "succeeded"`.
  - Edited child `captions.srt` contains updated text; exported child `output.mp4` has target dimensions (`1080×1080` or `1920×1080`); translated child `result.caption_language` equals requested code.
- **Failure modes & product reporting**:
  - Parent not `succeeded` -> `409`. Parent purged -> `410 Gone`. Parent belongs to another tenant -> `404`.
  - Calling `/edits` or `/exports` on an upload-caption job (`source_upload_id != null`) -> `409 {"detail": "videos made from uploads cannot be edited or exported yet"}` (Dashboard hides `ExportButtons` and `CaptionEditor` when `job.source_upload_id` is truthy).
  - Editing fact-checked medical video with captions violating research rules (`edited_caption_violations`) -> `422`.
  - Translating a fact-checked medical video (`research.json` exists) -> `422` (`"this video was fact-checked in its own language, so it cannot be translated"`).
  - Unsupported language (e.g. CJK/Arabic/Hebrew), target equals source language, wrong `captions` line count, or no server LLM configured when `captions` omitted (`NoTranslator`) -> `422`. Translation LLM failure -> `503`. Uploaded video's source upload deleted/expired before translation -> `409`.
  - Plan concurrency/quota reached -> `429` (`Retry-After: 30` on concurrency).
- **Automated coverage**:
  - `web/e2e/dashboard.spec.ts`: `editing a caption re-renders a new video`, `export square from the job page renders a 1080x1080 video`.
  - `scripts/e2e_journeys.py`: `J10 post-render` calls `POST /exports` with `{}`, `POST /translations` with `{"language": "es"}`, and `POST /edits` with `{}`, accepting `sx in (200, 201, 202, 422)`. Because `exports` requires `preset`, `edits` requires `captions`, and offline `translations` without `captions` hits `NoTranslator` (`422`), `J10` exercises only `422` validation on an offline stack and does not wait for rendered child jobs.
  - **GAP**: End-to-end successful caption translation (`POST /v1/jobs/{id}/translations` -> `202` -> `succeeded` child job, both via API and Dashboard `TranslateCaptions.tsx`) has **no** automated E2E coverage in `scripts/e2e_journeys.py` or `web/e2e/*.spec.ts`. `scripts/e2e_journeys.py` `J10` also lacks valid payloads + completion checks for `/edits` and `/exports`.

---

## J07. Channel Profiles, Presets, Brand Kits & Pilot Packages

- **Persona**: Multi-channel operator or agency standardizing voice, template, caption look, disclosures, cadence, and client brand kits across jobs.
- **Entry points**:
  - HTTP API: `POST /v1/channels`, `GET /v1/channels`, `GET /v1/channels/{profile_id}`, `GET /v1/channels/{profile_id}/versions/{version}`, `PATCH /v1/channels/{profile_id}`, `POST /v1/presets`, `GET /v1/presets`, `GET /v1/presets/{preset_id}`, `PATCH /v1/presets/{preset_id}`, `DELETE /v1/presets/{preset_id}`, `POST /v1/jobs` (`channel_id`, `preset_id`, `brand_kit_id`)
  - CLI: `video-studio channels create|list|show|edit|version`, `video-studio pilot`, `video-studio pilot-register` (no CLI subcommand exists for `/v1/presets`)
  - MCP: `list_presets`, `create_preset`, `delete_preset`
  - Web Dashboard: None (no dashboard UI exists for channels, presets, or brand kits).
- **Numbered steps**:
  1. **Create & version a channel profile**:
     - API: `POST /v1/channels` with `{"slug": "operator-daily", "name": "OPERATOR DAILY", "youtube_channel_id"?: "UC...", "config"?: ChannelConfig}` -> `201` `ChannelOut` (`version: 1`).
     - CLI: `video-studio channels create <slug> [--name ...] [--youtube-channel-id UC...] [--config channel.json]`.
     - Update config via `PATCH /v1/channels/{profile_id}` (`video-studio channels edit <id> --config ...`): changed `config` writes immutable `ChannelProfileVersion` `N+1` under row lock; identical `config` keeps `N`. Read historical config via `GET /v1/channels/{profile_id}/versions/{version}` (`video-studio channels version <id> <version>`).
  2. **Create presets & brand kits**:
     - API / MCP: `POST /v1/presets` with `{"kind": "preset", "name": "Daily", "config": {"template"?, "voice"?, "speed"?, "visuals"?, "transition"?, "effects"?, "caption_style"?, "caption_font"?, "caption_emoji"?}}` or `{"kind": "brand_kit", "name": "Client A", "config": {"caption_style"?, "caption_font"?, "caption_emoji"?, "colors"?: {"primary": "#...", "accent": "#..."}, "logo_url"?: "https://..."}}` -> `201` `PresetOut`.
     - Note (`docs/API.md`): `brand_kit` `colors` and `logo_url` are validated, stored, and returned, but the caption renderer does not read them yet. Similarly, `ChannelConfig.spend` limits are stored and validated, not enforced at job admission yet (`docs/CHANNELS.md`).
  3. **Generate a job using saved defaults**:
     - `POST /v1/jobs` with `topic` plus any combination of `preset_id`, `brand_kit_id`, and `channel_id`.
     - Option precedence (highest to lowest, `api.py:650-651`): explicit `JobCreate` fields > `preset_id` > `brand_kit_id` > `channel_id`.
     - Job snapshots `options.preset`, `options.brand_kit`, and `options.channel = {id, slug, version, youtube_channel_id}` so later edits or deletions never mutate existing jobs.
  4. **Optional — Server-side verified pilot package (`docs/PILOTS.md`)**:
     - Run `video-studio pilot --channel-config <channel.json> --brief <brief.json> --out <dir>` to render a short offline and run 8 verification checks (`checksum`, `decode`, `resolution`, `duration`, `audio`, `caption_timing`, `caption_text`, `frames`), writing `package.json` (`publish_ready: false`, `review.required: true`).
     - Run `video-studio pilot-register --tenant <uuid> --channel <slug> --package <dir> [--publish-at ...]` to register a succeeded `Job` and a `Publication` in `awaiting_review`.
- **Success signal**:
  - `POST /v1/channels` and `POST /v1/presets` return `201`; `POST /v1/jobs` with `channel_id` / `preset_id` / `brand_kit_id` returns `202` with inherited defaults and snapshot metadata in `JobOut.options`.
- **Failure modes & product reporting**:
  - Duplicate channel `slug` per tenant or duplicate preset `(kind, name)` per tenant -> `409`.
  - Unknown keys in `ChannelConfig` or `Preset` `config`, invalid hex colors, non-HTTPS `logo_url`, `per_video_usd > per_period_usd` -> `422`.
  - Passing a `brand_kit` UUID as `preset_id` (or vice versa), or another tenant's UUID -> `404`.
  - Passing `channel_id`, `preset_id`, or `brand_kit_id` together with `source_upload_id` -> `422`.
  - `pilot-register` with failed `verification.ok`, altered artifact SHA-256, or unsaved channel config version -> exits nonzero with `pilot-register: <reason>`.
- **Automated coverage**:
  - `scripts/e2e_journeys.py`: `J7 channel+preset` (`create channel`, `list channels`, `get channel`, `job with channel_id`, `create preset`).
  - **GAP**: Channel versioning (`PATCH /v1/channels/{id}`, `GET .../versions/{version}`), `brand_kit` creation and precedence (`request > preset > brand_kit > channel`), preset `PATCH`/`DELETE`, `pilot` / `pilot-register`, and any web UI (none implemented) have no coverage in `scripts/e2e_journeys.py` or `web/e2e/*.spec.ts`.

---

## J08. Publications: Connect Credential, Submit, Approve, Publish & Reconcile

- **Persona**: Channel operator publishing finished videos to YouTube with human review, cryptographic version/checksum pinning, scheduled slots, and interrupted-upload recovery.
- **Entry points**:
  - HTTP API: `PUT /v1/channels/{profile_id}/credential`, `DELETE /v1/channels/{profile_id}/credential`, `POST /v1/publications`, `GET /v1/publications`, `GET /v1/publications/{pub_id}`, `PATCH /v1/publications/{pub_id}`, `POST /v1/publications/{pub_id}/submit`, `POST /v1/publications/{pub_id}/approve`, `POST /v1/publications/{pub_id}/cancel`, `POST /v1/publications/{pub_id}/reconcile`, `POST /v1/publications/{pub_id}/resolve`
  - CLI: `video-studio youtube login`, `video-studio channels credential set|remove`, `video-studio publications create|list|show|edit|submit|approve|cancel|reconcile|resolve`, and direct one-shot `video-studio publish <job_id>`
  - Worker: Celery 60 s `publication_pass` + `video_studio.publish_due` (requires `VS_PUBLISHING_ENABLED=true`)
  - Web Dashboard: None (no dashboard UI exists for publications).
- **Numbered steps**:
  1. **Authenticate YouTube & bind credential to channel profile**:
     - Run `video-studio youtube login [--client-secrets <path>] [--no-browser]` (`cli.py:_youtube_login`), saving OAuth token (`youtube.upload` + `youtube.readonly` scopes) to `~/.config/video-studio/youtube_token.json` (`0600`).
     - Bind to channel profile (which must already have `youtube_channel_id` set): `video-studio channels credential set <profile_id> --from-youtube-login` (or `--file <json>`) -> `PUT /v1/channels/{profile_id}/credential` (`{"client_id", "client_secret", "refresh_token"}`). Server calls YouTube `channels.list(part="id", mine=True)`, verifies exact match with `profile.youtube_channel_id`, and seals the credential with `tenant_secrets` (AES-256-GCM).
     - Note (`docs/CHANNELS.md`, `docs/PUBLICATIONS.md`): **UNCONFIRMED against live YouTube** in repository evidence — live OAuth client setup is tracked under `TASK-0002`; tests verify against Google's client classes and fake `HttpError` responses.
  2. **Create draft publication**:
     - `POST /v1/publications` (`video-studio publications create <job_id> [--channel <id>] [--next-slot | --publish-at <RFC3339>] [--privacy private|unlisted|public] [--title ...] [--description ...] [--tags a,b]`) -> computes SHA-256 of `output.mp4`, applies channel `disclosures` (`contains_synthetic_media`, `made_for_kids`, `description_notice`), and returns `201` `PublicationOut` (`state: "draft"`, `metadata_version: 1`, `artifact_sha256`).
  3. **Edit & submit for review**:
     - Optional `PATCH /v1/publications/{pub_id}` (`video-studio publications edit <pub_id> ...`): any material change increments `metadata_version` and drops any existing approval.
     - `POST /v1/publications/{pub_id}/submit` (`video-studio publications submit <pub_id>`) transitions `draft -> awaiting_review`.
  4. **Human approval (exact version + checksum lock)**:
     - `POST /v1/publications/{pub_id}/approve` with `{"metadata_version": <int>, "artifact_sha256": "<hex>"}` (`video-studio publications approve <pub_id>` prints title, privacy, schedule, version, and SHA-256, requiring typed `'approve'` unless `--yes`) -> transitions `awaiting_review -> approved`.
  5. **Worker claim, upload & YouTube polling**:
     - With `VS_PUBLISHING_ENABLED=true`, worker `publication_pass` enqueues `video_studio.publish_due` (`claim_next` with `FOR UPDATE SKIP LOCKED`, 30 min lease), re-verifies artifact SHA-256 and bound channel credential, saves sealed Google resumable upload session URI immediately, uploads bytes (`uploading -> processing`), and `poll_youtube` calls `videos.list(part="status,processingDetails")` until `scheduled` or `published`.
  6. **Cancel or reconcile interrupted uploads**:
     - Pre-upload cancel: `POST /v1/publications/{pub_id}/cancel` (`video-studio publications cancel <pub_id>`).
     - Crash / `outcome_unknown` / expired 30 min lease -> row enters `reconciliation_required` (never auto-retried).
     - Run `POST /v1/publications/{pub_id}/reconcile` (`video-studio publications reconcile <pub_id>`), which sends an empty `PUT` (`Content-Range: bytes */<size>`) to the saved session URI: HTTP `200/201` -> `processing` with `external_video_id`; HTTP `308` -> `approved` (safe to re-upload); HTTP `404/410` -> stays `reconciliation_required` for manual check.
     - Settle manually after checking YouTube Studio via `POST /v1/publications/{pub_id}/resolve` (`video-studio publications resolve <pub_id> --video-id <yt_id> | --confirmed-absent`).
  7. **Alternative — Direct local CLI upload (bypassing server publication records)**:
     - `video-studio publish <job_id> [--privacy private|unlisted|public]` downloads `output.mp4` + `metadata.json`, uploads directly from the user's machine using `youtube_token.json`, and appends a local receipt to `~/.config/video-studio/publications.jsonl` (`0600`).
- **Success signal**:
  - `PublicationOut` progresses `draft -> awaiting_review -> approved -> uploading -> processing -> scheduled | published` with `external_video_id` populated (or `publications.jsonl` line written for direct CLI `publish`).
- **Failure modes & product reporting**:
  - `PUT .../credential` with missing `youtube_channel_id`, wrong YouTube channel, or missing fields -> `422`; YouTube lookup error -> `502`; missing `VS_SIGNING_SECRET` -> `503`. Changing `youtube_channel_id` via `PATCH /v1/channels/{id}` automatically disconnects the bound credential.
  - `POST /v1/publications` on unfinished/purged job, missing `output.mp4`, mismatched `channel_id`, or duplicate live intent `(channel, artifact_sha256)` -> `409` (duplicate includes `existing_id`); scheduled `publish_at` in the past or with `privacy != "private"`, or `next_slot` without cadence -> `422`.
  - `POST .../approve` with stale `metadata_version` or mismatched `artifact_sha256` -> `409`.
  - `POST .../cancel` once YouTube holds the video -> `409` naming the YouTube video ID and instructing the user to use YouTube Studio.
  - Worker upload errors: retryable `network` (< 5 attempts) or `quota` -> returns to `approved` with exponential/6h `next_attempt_at`; `auth`, `rejected`, `missing_file`, or exhausted retries -> `failed` with `last_error` and `last_error_kind`.
- **Automated coverage**:
  - `scripts/e2e_journeys.py`: `J8 integrations` covers **only** `GET /v1/publications` (`list publications` -> `200`).
  - **GAP**: Connecting channel credentials (`PUT/DELETE /v1/channels/{id}/credential`), creating/editing/submitting/approving/canceling publications (`POST/PATCH /v1/publications/*`), worker upload loop (`publish_due`), `reconcile`/`resolve`, and CLI `video-studio publish` have no coverage in `scripts/e2e_journeys.py` or `web/e2e/*.spec.ts`.

---

## J09. Webhooks (Secret Setup, Signed Job Delivery & Delivery Inspection)

- **Persona**: Backend developer integrating Video Studio into an external application without polling job status.
- **Entry points**:
  - HTTP API: `POST /v1/webhooks/secret`, `GET /v1/webhooks/secret`, `POST /v1/jobs` (`webhook_url`), `GET /v1/jobs/{job_id}/webhook`
  - CLI: `video-studio webhooks secret create [--yes]`, `video-studio webhooks secret show`, `video-studio webhooks status <job_id> [--json]`
  - MCP: `create_job(..., webhook_url=...)`
  - Web Dashboard: None.
- **Numbered steps**:
  1. **Create or rotate signing secret**:
     - `POST /v1/webhooks/secret` (`video-studio webhooks secret create`) -> seals secret with `VS_SIGNING_SECRET` and returns `201 {"secret": "whsec_...", "created_at": "..."}` once (`GET /v1/webhooks/secret` returns `{"configured": bool, "created_at": ...}`, never the raw secret).
  2. **Submit job with `webhook_url`**:
     - `POST /v1/jobs` with `{"topic": "...", "webhook_url": "https://<public-host>/hook"}` (`api.py:653-702` validates URL shape + public DNS resolution + secret existence, then inserts `WebhookDelivery` row in `pending` state). Note: only `POST /v1/jobs` accepts `webhook_url` (not batches, draft renders, edits, or exports).
  3. **Receive & verify signed callback**:
     - Within ~10 s of job reaching `succeeded`, `failed`, or `cancelled`, worker sweep POSTs JSON `{"id": "<delivery_id>", "event": "job.succeeded"|"job.failed"|"job.cancelled", "job": {...}}` with headers `X-VS-Event`, `X-VS-Delivery`, and `X-VS-Signature: t=<unix_s>,v1=<hmac_sha256(secret, t + "." + raw_body)>`.
     - Receiver verifies HMAC-SHA256 + 5-minute timestamp window, deduplicates on `X-VS-Delivery`, and returns HTTP `2xx` within 10 s.
  4. **Inspect delivery status**:
     - `GET /v1/jobs/{job_id}/webhook` (`video-studio webhooks status <job_id>`) returns `status` (`pending`, `delivered`, `failed`), `attempts`, `next_attempt_at`, `last_status_code`, `last_error`, `delivered_at`.
- **Success signal**:
  - Receiver answers `2xx`; `GET /v1/jobs/{job_id}/webhook` shows `status: "delivered"`, `delivered_at != null`.
- **Failure modes & product reporting**:
  - `POST /v1/webhooks/secret` without `VS_SIGNING_SECRET` on server -> `503 {"detail": "webhook secrets are not available"}`.
  - `POST /v1/jobs` with `webhook_url` before creating a signing secret, non-HTTPS URL, embedded credentials, or host resolving to private/loopback IP -> `422` on `body.webhook_url`.
  - Receiver non-2xx (including `3xx` redirects, which are not followed) or > 10 s timeout -> retried at 30 s, 2 min, 10 min, 1 h, and 6 h (6 total attempts), then marked `status: "failed"` with `last_error` (`timed out`, `non-2xx response`, etc.). DNS rebinding to non-public IP at send time -> refused immediately without retry. Rotating `VS_SIGNING_SECRET` on server -> fails with `signing secret unavailable` (never sent unsigned).
  - `GET /v1/jobs/{job_id}/webhook` on a job without a webhook or owned by another tenant -> `404`.
- **Automated coverage**:
  - `scripts/e2e_journeys.py`: `J8 integrations` covers **only** `POST /v1/webhooks/secret` (`create webhook secret` -> `201`).
  - **GAP**: Submitting a job with `webhook_url`, verifying signed `X-VS-Signature` delivery/retries, SSRF refusal on `webhook_url`, and `GET /v1/jobs/{job_id}/webhook` have no coverage in `scripts/e2e_journeys.py` or `web/e2e/*.spec.ts`.

---

## J10. Billing, Plan Limits, Quotas & Rate Limiting

- **Persona**: Tenant owner checking quota usage, hitting plan admission caps, or upgrading/managing a subscription via Stripe.
- **Entry points**:
  - HTTP API: `GET /v1/account`, `GET /v1/analytics`, `POST /v1/billing/checkout`, `POST /v1/billing/portal`, `POST /v1/billing/webhook`
  - Web Dashboard: `/` (plan badge), `/settings#usage`, `/stats` (no Stripe checkout/portal button exists in the web UI)
  - CLI: `video-studio account [--json]`, `video-studio stats [--days N]` (no Stripe billing CLI subcommand exists)
  - Operator Stripe setup: `scripts/stripe_setup.sh --pro-cents <N> --business-cents <N>`
- **Numbered steps**:
  1. **Check current plan & usage**:
     - `GET /v1/account` (`video-studio account`) returns `plan` (`free`, `pro`, `business`), `limits`, and `usage` (`period_start`, `period_end` anchored to `tenant.created_at.day`, `render_seconds_used`, `jobs_running`).
     - Plan table (`src/video_studio/quotas.py`, `src/video_studio/config.py`):
       - `free`: 300 render s/mo, 1 concurrent job (10 queued in batch), 60 s max video, 250 MB / 120 s max upload, 1 GB upload storage, 20 `/v1/scripts`+`/v1/research` LLM calls/mo.
       - `pro`: 6,000 render s/mo, 3 concurrent jobs (30 queued in batch), 180 s max video, 1 GB / 300 s max upload, 10 GB upload storage, 300 LLM calls/mo.
       - `business`: 60,000 render s/mo, 10 concurrent jobs (100 queued in batch), 600 s max video, 3 GB / 1800 s max upload, 30 GB upload storage, 3,000 LLM calls/mo.
  2. **Start Stripe Checkout upgrade**:
     - `POST /v1/billing/checkout` with `{"plan": "pro" | "business"}` -> creates Stripe customer (`tenant.stripe_customer_id`) if absent, resolves price lookup key (`vs_pro_monthly` or `vs_business_monthly`), and returns `200 {"url": "https://checkout.stripe.com/..."}`.
  3. **Apply plan change via Stripe webhook**:
     - Stripe calls `POST /v1/billing/webhook` with `Stripe-Signature` header (5-minute tolerance). `_apply_stripe_event` deduplicates on `StripeEvent.id`, verifies `tenant.stripe_customer_id == customer`, enforces monotonic subscription/event ordering (`StripeSubscription`), sets `tenant.plan` to `pro`/`business` on `active`/`trialing`, reverts to `free` on `deleted`/`canceled`/`unpaid`/`incomplete_expired`, and keeps current plan on `past_due`.
  4. **Manage or cancel via Stripe Customer Portal**:
     - `POST /v1/billing/portal` -> returns `200 {"url": "https://billing.stripe.com/..."}`.
- **Success signal**:
  - `POST /v1/billing/checkout` and `/portal` return redirect `url`; verified webhook returns `200 {"received": true, "applied": true, "plan": "..."}` and `GET /v1/account` reflects updated `plan` and `limits`.
- **Failure modes & product reporting**:
  - Concurrency cap reached on single-job routes (`POST /v1/jobs`, `/edits`, `/exports`, `/translations`) -> `429 {"detail": "concurrency limit reached"}` with `Retry-After: 30` (checked before monthly quota; Dashboard translates to *"Your plan's limit of videos are already queued or rendering..."*).
  - Monthly render seconds exhausted -> `429 {"detail": "monthly render quota exceeded"}` with `Retry-After` = seconds until `next_period_start`.
  - Batch/experiment over `10 * max_concurrent_jobs` or remaining monthly render budget -> whole request rejected with `429` (no `Retry-After` on queue-cap refusal; zero jobs created).
  - Monthly `/v1/scripts` + `/v1/research` LLM call cap exhausted -> `429 {"detail": "this plan's monthly budget of N script and research calls is used up"}` with `Retry-After`.
  - Per-key rate-limit bucket (`read`, `write`, `upload`, `studio`, `llm`) exhausted -> `429 {"detail": "rate limit exceeded"}` with `Retry-After`.
  - Billing errors: invalid plan name -> `422`; `VS_STRIPE_SECRET_KEY` or `VS_STRIPE_WEBHOOK_SECRET` unset -> `503 {"detail": "billing is not configured"}`; `POST /v1/billing/portal` before first checkout -> `409 {"detail": "no billing account yet; start a checkout first"}`; bad `Stripe-Signature` -> `400`; upstream Stripe failure -> `502/503 {"detail": "the billing provider could not complete this request; retry later"}`.
- **Automated coverage**:
  - `scripts/e2e_journeys.py`: `J8 integrations` (`billing checkout unconfigured -> 503 (not 500)`, `billing bad plan -> 422`); `J1 onboarding` (`account`).
  - `web/e2e/dashboard.spec.ts`: `stats page shows usage`.
  - **GAP**: End-to-end Stripe checkout/portal/webhook plan transition, `429` concurrency/monthly-quota/rate-limit admission refusals in E2E, and any Dashboard UI for upgrading plans (`/settings#usage` has no upgrade/portal buttons) are **GAP**s in `scripts/e2e_journeys.py` and `web/e2e/*.spec.ts`.

---

## J11. Purge & Data Retention (Post-Download Server Deletion & Upload TTLs)

- **Persona**: Privacy- or storage-conscious creator deleting server-side media artifacts after downloading finished videos.
- **Entry points**:
  - HTTP API: `POST /v1/jobs/{job_id}/purge`, `DELETE /v1/uploads/{upload_id}`
  - Web Dashboard: `/jobs/[id]` (`DeleteFromServer.tsx`)
  - CLI: `video-studio purge <job_id> [--yes]` (aliases: `delete`, `rm`, `remove`), `video-studio menu` (Job View key `x`)
  - Worker sweep: automatic upload TTL expiration (`PENDING_UPLOAD_TTL = 24h`, `READY_UPLOAD_TTL = 7d`)
- **Numbered steps**:
  1. **Download artifacts**: User downloads `output.mp4` (and optional sidecars) via `/jobs/[id]` `"Download MP4"` (which sets `prompted=true` and smooth-scrolls `#delete-from-server` into view) or `video-studio show <job_id>`.
  2. **Confirm & purge**:
     - API: `POST /v1/jobs/{job_id}/purge` with `{"confirm_downloaded": true}`.
     - Dashboard: Check `"I have downloaded and saved this video"` (enables `"Delete video from server"`) -> click button (`POST /api/jobs/${jobId}/purge`).
     - CLI: `video-studio purge <job_id>` prompts `Type 'delete' to confirm:` (unless `--yes`); TUI dialog requires typing `delete`.
  3. **Server deletion & cascade**:
     - Deletes job directory files (`output.mp4`, `captions.srt`, `timeline.json`, `metadata.json`, `cover.jpg`, intermediate media/audio), sets `job.purged_at = utcnow()`, and preserves the `Job` DB row for usage/analytics accounting.
     - Cascade (`api.py:_purge_source_upload`): if the job used `source_upload_id` or `voiceover_upload_id` and no other `queued`/`running` job references that upload, deletes the upload's files and marks `Upload.status = "deleted"`.
  4. **Automatic upload retention sweep**:
     - Unfinished (`pending`) uploads expire 24 h after `created_at`; `ready` uploads expire 7 days after `completed_at` unless used by a `queued` or `running` job.
- **Success signal**:
  - `POST /v1/jobs/{id}/purge` returns `200` `JobOut` with `purged_at` timestamp (idempotent on repeat calls).
  - Subsequent `GET /v1/jobs/{id}/files`, `POST .../edits`, `POST .../exports`, and `POST .../translations` return `410 Gone`.
  - Dashboard hides download/edit/export controls and renders `<Notice title="Files removed">`.
- **Failure modes & product reporting**:
  - Missing or `false` `confirm_downloaded` -> `422`.
  - Job still `queued` or `running` -> `409 {"detail": "job is still running; cancel it or wait until it finishes"}`.
  - An active `StudioProject` (`deleted_at IS NULL`) was created from `job_id` -> `409 {"detail": "a studio project is made from this video; delete the project first"}`.
  - `DELETE /v1/uploads/{id}` while a `queued`/`running` job uses it or while `completing` check runs -> `409`.
- **Automated coverage**:
  - `scripts/e2e_journeys.py`: `J5 lifecycle` (`purge finished job`, `files gone after purge (410)`, `purge is idempotent`, `purge without confirm -> 422`).
  - `web/e2e/dashboard.spec.ts`: `delete from server needs the download confirmation, then removes the files`.
  - `web/e2e/create-flow.spec.ts`: download -> `"Download started."` prompt -> confirm checkbox -> `"Files removed"`.
  - **GAP**: Purge cascade deleting source/voiceover uploads, `409` refusal when a `StudioProject` references the job, and automatic 24h/7d upload TTL sweeps have no coverage in `scripts/e2e_journeys.py` or `web/e2e/*.spec.ts`.

---

## J12. Creator Recording to Multi-Channel Delivery (`video-studio-creator` & Studio Word-Editing API)

- **Persona**: Personal-brand creator turning raw long-form camera/screen recordings into a pause-trimmed full episode plus 9:16 highlight clips, reviewed locally and routed to YouTube, Instagram, TikTok, Facebook, LinkedIn, X, and Threads via Postiz, or editing transcripts word-by-word via `/v1/studio/*`.
- **Entry points**:
  - Creator CLI (`src/video_studio/creator/cli.py`): `video-studio-creator --config creator.json <init|login-publisher|channels|connect-channel|doctor|prepare|review|payload|record-tiktok-consent|publish|run|watch|install-service|status|reconcile|resume|link-post|retry-rejected>`
  - Studio HTTP API (`src/video_studio/studio_api.py`, `clips_api.py`): `POST /v1/studio/media`, `POST /v1/studio/media/import`, `POST/GET /v1/studio/projects`, `GET /v1/studio/folders`, `GET/PATCH/DELETE /v1/studio/projects/{id}`, `POST /v1/studio/projects/{id}/transcribe`, `GET /v1/studio/projects/{id}/transcript`, `POST/GET /v1/studio/projects/{id}/edits`, `POST /v1/studio/projects/{id}/edits/undo`, `POST /v1/studio/projects/{id}/instructions`, `POST /v1/studio/projects/{id}/render`, `POST /v1/studio/projects/{id}/clips`, `POST /v1/studio/projects/{id}/cleanup`, `POST /v1/studio/projects/{id}/revoice`, `GET /v1/studio/projects/{id}/timeline`, `POST /v1/studio/animations`, `GET /v1/studio/usage`, `GET /v1/studio/capabilities`, `POST /v1/clips/suggest`
  - Standalone local CLIs: `video-studio repurpose <video>`, `video-studio clips <srt>`, `video-studio scenes <video>`, `video-studio chart "<request>" --data <csv>`, `video-studio anim <brief|research|cast|script|shotplan> --job-dir <dir>`
- **Numbered steps**:
  1. **One-time setup & channel binding**:
     - `video-studio-creator --config creator.json init` (writes policy with `targets: []`).
     - `video-studio login --url <studio_origin>` and `video-studio-creator --config creator.json login-publisher` (verifies Postiz API key via `GET /integrations` against `https://api.postiz.com/public/v1` and saves `publisher-credential.json` mode `0600`).
     - `video-studio-creator --config creator.json channels` -> `connect-channel <youtube|instagram|instagram-standalone|tiktok|facebook|linkedin|linkedin-page|x|threads> [--integration-id <id>] [--format short|long|both]` -> `doctor` (checks tenant limits, `/v1/studio/capabilities`, `ffmpeg`/`ffprobe`, and target count).
  2. **Ingest & Studio preparation (`prepare` / `run` / `watch`)**:
     - Run `video-studio-creator --config creator.json prepare <recording.mp4>` (or `run <recording.mp4> [--topic "..."]`, or `watch [--once]` monitoring `~/Movies/CreatorInbox` every 30 s for files unchanged >= 60 s; optional macOS LaunchAgent via `install-service`).
     - Copies immutable original to `~/.local/share/video-studio/creator/<profile>/recordings/<id>/source.*` (SHA-256 deduplicated), uploads via `/v1/uploads`, creates project via `POST /v1/studio/projects`, transcribes via `POST .../transcribe`, exports `transcript.{json,txt,srt,vtt}`, applies conservative pause-trimming via `POST .../edits` (`remove_silences`), renders full aspect-ratio video (`POST .../render` when `editing.long_video` is enabled) and 9:16 highlight clips (`POST .../clips`), extracts real-frame JPEG thumbnails, and writes `manifest.json` + local `review.html`.
  3. **Review & TikTok per-item consent**:
     - `video-studio-creator --config creator.json review <recording_id>` opens `review.html` in browser.
     - For TikTok targets, inspect exact payload and SHA-256 digest via `payload <recording_id> <asset_id> <target>`, then attest reviewed creator controls (`privacy_level`, `duet`, `stitch`, `comment`, `autoAddMusic`, `brand_content_toggle`, `brand_organic_toggle`, `content_posting_method`) via `record-tiktok-consent <recording_id> <asset_id> <target> --payload-sha256 <digest> --creator-controls-confirmed`.
  4. **Publish & reconcile receipts**:
     - `video-studio-creator --config creator.json publish <recording_id>` (or automatic in `run`/`watch` when `auto_publish: true`): uploads media to Postiz, schedules posts (default +30 m first slot, 24 h spacing per account), and records durable per-destination state (`submitted`, `needs_action` for TikTok `UPLOAD` inbox drafts, `reconciliation_required` on lost responses).
     - `video-studio-creator --config creator.json reconcile [recording_id]` queries Postiz post list and promotes `submitted -> published` **only** when a verified platform URL is returned.
     - Recovery commands: `resume <recording_id>`, `link-post <recording_id> <delivery_key> <post_id>`, `retry-rejected <recording_id> <delivery_key>`.
     - Note (`docs/CREATOR_PIPELINE.md`): **UNCONFIRMED against live Postiz / social accounts** — live social delivery requires activation evidence on real owned channel IDs; focused offline/FFmpeg tests exist in `tests/creator/`.
  5. **Direct `/v1/studio/*` word-level editing (API / MCP)**:
     - Upload (`POST /v1/studio/media` <= 512 MB multipart, `POST /v1/studio/media/import` from public HTTPS URL, or `POST /v1/studio/projects` from `upload_id`/`job_id`) -> `POST .../transcribe` -> `GET .../transcript` -> `POST .../edits` (`delete_words`, `keep_words`, `move_words`, `delete_range`, `keep_range`, `remove_fillers`, `remove_silences`, `reset`) or `POST .../instructions` (natural-language edit via agent) / `POST .../edits/undo` -> `POST .../cleanup` (audio high-pass/denoise/EQ/-16 LUFS), `POST .../revoice` (TTS splice), `POST .../render`, `POST .../clips`, `GET .../timeline?format=otio|fcpxml|edl`, `POST /v1/studio/animations` (`503` unless `VS_STUDIO_ANIMATION` set; `animationunlimited` private generator **UNCONFIRMED** end-to-end in this repo).
- **Success signal**:
  - `video-studio-creator status` shows `preparation: "prepared"`, `deliveries` counts by state, and `published_urls` populated after `reconcile`.
  - Studio API render jobs reach `succeeded` with `output.mp4`, `captions.srt`, `transcript.{txt,srt,vtt,json}`, `edit.{otio,fcpxml,edl}`, `cut.json`.
- **Failure modes & product reporting**:
  - Oversized full-video duration exceeding tenant `limits.max_video_seconds` -> `CreatorStudio` refuses before uploading.
  - Missing/bad file permissions on `publisher-credential.json` (must be local owner, mode `0600`) or changed `postiz_base_url` -> raises `StateError` refusing to send credential.
  - Missing or mismatched `--payload-sha256` for TikTok -> item stays held while other channels proceed.
  - Lost HTTP response / 5xx after submission intent saved -> `reconciliation_required` (never blindly re-posted; `retry-rejected` refuses items with an existing `post_id` or uncertain outcome).
  - `/v1/studio/*` errors: `GET .../transcript` before transcription -> `409`; `POST .../edits/undo` with no active edit -> `409`; private IP on `POST /v1/studio/media/import` -> `422`; `POST .../instructions` with agent off -> `503`; `POST /v1/studio/animations` with `VS_STUDIO_ANIMATION=off` -> `503` (or `422` on `9:16` with `animationunlimited`).
- **Automated coverage**:
  - **GAP**: Neither `scripts/e2e_journeys.py` nor `web/e2e/*.spec.ts` covers `video-studio-creator`, `/v1/studio/*`, `/v1/clips/suggest`, `video-studio repurpose`, `video-studio chart`, or `video-studio anim` (covered only in pytest suites `tests/creator/`, `tests/test_studio_*.py`, `tests/test_anim_*.py`).

---

## J13. Conversational, MCP & Voice Agents (Dashboard, CLI, MCP & Fish Audio WhatsApp)

- **Persona**: Creator directing video production in natural language via the web chat/automations UI, terminal `ask`, an external MCP client (Claude Code / Codex), or a WhatsApp Business / WebRTC voice call via Fish Audio.
- **Entry points**:
  - **13A. Conversational Agent**:
    - Dashboard: `/agent` (`agent/page.tsx`), `/agent/schedules` (`Automations`), `/agent/costs`, `/agent/trace`
    - CLI: `video-studio ask "<prompt>"` (alias `agent`, or quoted/multi-word free text `video-studio "make a video..."`); operator `video-studio agent-costs [--month YYYY-MM]` and `video-studio agent-reconcile <entry_id> --usd <amount> --note "..."`
    - HTTP API: `GET /v1/agent/status`, `POST/GET /v1/agent/conversations`, `GET /v1/agent/conversations/{id}`, `POST /v1/agent/conversations/{id}/messages[?wait=false]`, `GET /v1/agent/conversations/{id}/events`, `POST .../runs/{run_id}/{interrupt,steer,answer}`, `GET/POST .../outcomes[/{outcome_id}/cancel]`, `GET .../runs`, `GET .../actions`, `PUT .../grants`, `PUT .../tool-modes`, `GET .../trace`, `GET /v1/agent/tools`, `GET /v1/agent/costs`, `GET/POST/DELETE /v1/agent/memory`, `POST/GET /v1/agent/schedules`, `GET/POST /v1/agent/schedules/{id}/{pause,resume,cancel,occurrences}`, `GET/POST /v1/agent/alerts[/{id}/read]`
  - **13B. MCP Server**:
    - Stdio binary: `video-studio-mcp` (`src/video_studio/mcp_server.py`, 34 tools)
  - **13C. Fish Audio WhatsApp & Voice Agent**:
    - CLI: `video-studio fish-agent setup`, `video-studio fish-agent status`, `video-studio fish-agent bind-whatsapp <phone_number_id>`
    - HTTP API: `GET /v1/fish-agent/status`, `POST /v1/fish-agent/session`, `POST /v1/fish-agent/action`, `POST /v1/research`, `POST /v1/fish-agent/webhooks/inbound`, `POST /v1/fish-agent/webhooks/events`, and loopback-only browser preview `GET /fish-agent/preview` (`POST /fish-agent/preview/session`, `GET /fish-agent/preview/feed`)
- **Numbered steps**:
  1. **13A — Conversational Agent chat, permissions, outcomes, memory & schedules**:
     - Operator enables `VS_AGENT_ENABLED=true` and `VS_ANTHROPIC_API_KEY` (or `VS_OPENROUTER_API_KEY`) with `VS_AGENT_MONTHLY_BUDGET_USD` (default `$50`).
     - User opens `/agent` (or runs `video-studio ask "Make a video about tides"`), creating a conversation (`POST /v1/agent/conversations`) and sending a turn (`POST .../messages?wait=false` -> `202`, polling `GET .../events?after=<seq>` every 2 s in UI / 1 s in CLI).
     - Mid-run controls: click `"Stop"` (`POST .../interrupt`) or submit follow-up text into running turn (`POST .../steer`, up to 5 unread messages).
     - Grants & permission modes: grant destructive tools (`cancel_job`, `purge_job`, `delete_upload`, `delete_draft`, `delete_caption_font`, `create_schedule`, `resume_schedule`, `cancel_schedule`, `forget_note`) via checkboxes (`PUT .../grants`); set per-tool mode (`auto`, `ask`, `check_first`) via `"When to ask you first"` (`PUT .../tool-modes`) and answer waiting runs (`POST .../runs/{run_id}/answer` `{"approve": bool}`).
     - Automated video checks (`set_outcome`): grades finished job via `ffprobe`/`volumedetect`/`captions.srt` (`video_file`, `shape`, `duration`, `audio_not_silent`, `captions_timing`, `must_mention`) and triggers up to `VS_AGENT_OUTCOME_MAX_REVISIONS` (2) unattended revision runs on failure (`GET .../outcomes`, `"Stop checking"` -> `POST .../outcomes/{id}/cancel`).
     - Account memory: add/list/delete up to 20 notes (`<= 300` chars) at `/agent` `"Memory"` (`GET/POST/DELETE /v1/agent/memory`).
     - Schedules & alerts: create cron (`>= 60` min interval) or bounded `continuous` (`delay_seconds >= 300`, `max_runs <= 100`) schedules at `/agent/schedules` (`POST /v1/agent/schedules`), pause/resume/cancel, inspect past occurrences, and dismiss auto-pause alerts at `/agent` (`POST /v1/agent/alerts/{id}/read`).
     - Inspect spend & traces at `/agent/costs` (`GET /v1/agent/costs`) and `/agent/trace?c=<id>` (`GET .../trace`).
  2. **13B — MCP Server (`video-studio-mcp`)**:
     - Install with `mcp` extra and register `video-studio-mcp` in MCP client config with `VS_API_URL` and `VS_API_KEY` (or prior `video-studio login`).
     - Client invokes stdio tools (`create_job`, `job_status`, `job_files`, `list_presets`, `create_preset`, `delete_preset`, `list_templates`, `list_voices`, `suggest_clips`, `list_assets`, `upload_asset`, `delete_asset`, `upload_media`, `import_media_from_url`, `create_project`, `list_projects`, `list_folders`, `get_project`, `update_project`, `delete_project`, `transcribe`, `get_transcript`, `edit_transcript`, `list_edits`, `undo_edit`, `edit_with_instruction`, `render`, `make_clips`, `clean_audio`, `revoice_phrase`, `export_timeline`, `make_animated_video`, `list_jobs`, `wait_for_job`, `cancel_job`, `download_job_files`, `get_studio_usage`, `get_studio_capabilities`).
  3. **13C — Fish Audio WhatsApp & WebRTC Voice Agent**:
     - Configure `VS_FISH_API_KEY` (plus optional `VS_FISH_AUDIO_VOICE`, `VS_FISH_AUDIO_TTS_MODEL`, `VS_FISH_WEBHOOK_SECRET`), import Meta WABA number in Fish Audio console, point Meta `calls` webhook to `https://api.fish.audio/webhooks/whatsapp`, and run `video-studio fish-agent setup --studio-url <https_url> --studio-api-key "$VS_API_KEY"` (and `fish-agent bind-whatsapp <phone_number_id>`).
     - Inbound WhatsApp call triggers `POST /v1/fish-agent/webhooks/inbound` (verified with `X-Fish-Webhook-Signature`), returning `dynamic_variables`; voice tool calls hit `POST /v1/research` and `POST /v1/fish-agent/action` (`confirm: true` required for tools with `needs_grant`); call completion hits `POST /v1/fish-agent/webhooks/events` (deduplicated by `event_id`).
     - Browser WebRTC voice session mints token via `POST /v1/fish-agent/session` (or local direct-loopback UI `GET http://127.0.0.1:8000/fish-agent/preview` with CSRF cookie `vs_preview_session`).
- **Success signal**:
  - 13A: `run.status == "succeeded"`, `agent_actions` audit log records `outcome: "ok"`, `GET /v1/agent/costs` reconciles token spend, and `outcomes` reaches `status: "passed"`.
  - 13B: MCP tools return JSON / saved file paths within `dest_dir` (path-traversal guarded by `_safe_download_target`).
  - 13C: `GET /v1/fish-agent/status` shows `configured: true` and 30+ actions; `POST /v1/fish-agent/action` returns `200 {"ok": true, "action": ..., "result": ...}`.
- **Failure modes & product reporting**:
  - Agent off (`VS_AGENT_ENABLED=false` or missing model key) -> `POST` run routes return `503`; Dashboard `/agent` shows `<Notice title="The agent is off">` and disables `"Message"`/`"Send"`, while read/pause/cancel/memory/costs/trace routes continue working (`200`); CLI `ask` prints `The agent is off on this server. Make a video now with video-studio make "<topic>".`
  - Un-granted destructive tool -> audit row records `outcome: "denied"` (`POST /v1/fish-agent/action` without `confirm: true` returns `409` asking for caller confirmation).
  - Concurrent message while conversation is running or `waiting` -> `409`; > 4 background `?wait=false` runs -> `503` with `Retry-After`; > 5 unread `steer` messages -> `429`.
  - Budget/step/time limit reached -> HTTP `200` with `run.status = "stopped"` and `stop_reason` (`budget`, `call_limit`, `tool_limit`, `time_limit`, `too_long`); schedule auto-pauses after 3 consecutive failures or budget exhaustion and writes an unread `AgentAlert`.
  - Memory note resembling a secret/API key -> `422` (not echoed; UI shows `agent-memory-problem` warning `"key, token"`).
  - Fish Audio unconfigured -> `POST /v1/fish-agent/session` returns `503`; bad `X-Fish-Webhook-Signature` -> `401`; accessing `/fish-agent/preview` through a tunnel/proxy header or non-loopback host -> `404`.
- **Automated coverage**:
  - `web/e2e/agent.spec.ts`: agent off disabled UI + agent on chat -> `create_job` -> XSS plain-text escaping -> `cancel_job` denied without grant -> granted and cancelled -> path-traversal `404`.
  - `web/e2e/agent_follow.spec.ts`: live step streaming across reload, `Stop` interrupt, and mid-run `steer` (`Add to run`).
  - `web/e2e/agent_permissions.spec.ts`: `ask` mode halts tool execution across reload, `No` declines, `Yes, run it` executes.
  - `web/e2e/agent_outcomes.spec.ts`: passing video check (`100%`), failing `must_mention` auto-revision, and `Stop checking` cancel.
  - `web/e2e/agent_memory.spec.ts`: user/agent notes, HTML escaping, secret-looking note refusal, deletion persistence.
  - `web/e2e/agent_schedules.spec.ts` & `web/e2e/automation-empty.spec.ts`: empty state, cron validation, create/pause/resume/cancel, off-mode pause/cancel, continuous loop execution + link to conversation.
  - `web/e2e/agent_alerts.spec.ts`: stopped-schedule alert banner and `"Mark read"` persistence.
  - `web/e2e/agent_costs.spec.ts`: `/agent/trace` model/tool call breakdown and `/agent/costs` month navigation.
  - **GAP**: CLI `video-studio ask`, MCP server (`video-studio-mcp`), and Fish Audio WhatsApp / WebRTC Voice Agent (`/v1/fish-agent/*`, `/v1/research`, `video-studio fish-agent`) have **no** coverage in `scripts/e2e_journeys.py` or `web/e2e/*.spec.ts` (covered only in pytest unit/integration tests).

---

## J14. Commissioning (Video Ideas: Evidence-Backed Concept Review & Brief Dispatch)

- **Persona**: Editorial lead generating evidence-backed concept commissions for a channel profile, reviewing/revising/approving a pinned content hash, and dispatching an approved production brief.
- **Entry points**:
  - HTTP API (`src/video_studio/commissioning_api.py`): `POST /v1/commissioning/runs`, `GET /v1/commissioning/commissions`, `GET /v1/commissioning/commissions/{commission_id}`, `POST /v1/commissioning/commissions/{commission_id}/decisions`, `POST /v1/commissioning/commissions/{commission_id}/revisions/{revision}/submit`, `GET /v1/commissioning/commissions/{commission_id}/brief`, `POST /v1/commissioning/commissions/{commission_id}/dispatch`, `GET /v1/commissioning/receipts/{receipt_id}`
  - CLI (`src/video_studio/cli_commissioning.py`): `video-studio commissioning <run|list|show|revise|submit|decide|approve|reject|brief|dispatch|receipt>`
  - Web Dashboard: None.
- **Numbered steps**:
  1. **Start commissioning run**:
     - `POST /v1/commissioning/runs` with `{"channel_profile_id": "<uuid>", "fixture_id": "synthetic-sufficient" | "synthetic-insufficient", "requested_count": 1..5}` (`video-studio commissioning run --channel <id> [--fixture ...] [--count 5]`).
     - Slice 1 uses deterministic synthetic fixtures labeled `SYNTHETIC FIXTURE (not real channel data)` and requires >= 2 supporting evidence items per concept (with `synthetic-insufficient` and count 5, produces 2 commissions and reports `shortfall` of 3 rather than inventing unsupported concepts).
  2. **Inspect commissions**:
     - `GET /v1/commissioning/commissions[?run_id=...&status=...]` (`commissioning list`) and `GET /v1/commissioning/commissions/{id}` (`commissioning show`), returning `current_revision` and `revision.content_hash`.
  3. **Review, revise, defer, reject, or approve**:
     - `POST /v1/commissioning/commissions/{id}/decisions` with `{"decision": "approve"|"revise"|"reject"|"defer", "revision": <int>, "content_hash": "<64-hex>", "notes"?: "...", "changes"?: {...}}`.
     - If `revise`: opens revision `N+1` as `draft`; submit it for review via `POST .../revisions/{N+1}/submit` (`commissioning submit <id> --revision <N+1>`).
     - If `approve`: sets commission to `approved` and materializes a production brief with `publication_authorized: false` (`GET .../brief` / `commissioning brief <id>`).
  4. **Dispatch approved brief**:
     - `POST /v1/commissioning/commissions/{id}/dispatch` with required header `Idempotency-Key` and body `{"producer": "dry_run", "brief_hash": "<brief_hash>"}` (`commissioning dispatch <id> --brief-hash ... --idempotency-key ...`) -> moves commission to `dispatched` and returns `201` receipt (`status: "dry_run_validated"`, `downstream_job_id: null`, `publication_invoked: false`), inspectable via `GET /v1/commissioning/receipts/{receipt_id}`.
- **Success signal**:
  - `POST .../runs` -> `201` run with `commissions`; `approve` -> `201` with `brief`; `dispatch` -> `201` receipt (`200` with `replayed: true` on identical idempotent replay).
- **Failure modes & product reporting**:
  - Unknown or cross-tenant channel/commission/receipt -> `404`.
  - Stale `revision`, mismatched `content_hash`, conflicting decision on already-decided revision, `GET .../brief` before approval, second dispatch of an already-dispatched commission, or `Idempotency-Key` reused with different dispatch parameters -> `409`.
  - Non-`dry_run` producers (`filmfusion_draft`, `filmfusion_job`, `animation_studio` are reserved in Slice 1), unknown `changes` fields, or empty `changes` on `revise` -> `422`.
- **Automated coverage**:
  - **GAP**: None of `/v1/commissioning/*` or `video-studio commissioning` is covered in `scripts/e2e_journeys.py` or `web/e2e/*.spec.ts`.

---

## J15. Faceless Niche Scout (`video-studio scout`)

- **Persona**: Creator researching ranked faceless YouTube channel formats backed by supplied source evidence.
- **Entry points**:
  - CLI (`src/video_studio/cli.py:_scout`, `src/video_studio/scout/niches.py`): `video-studio scout "<topic>" [--evidence <sources.json>] [--limit 5]`
  - HTTP API / Web Dashboard: None (local CLI command calling OpenRouter directly).
- **Numbered steps**:
  1. Configure `VS_OPENROUTER_API_KEY` in `.env` (uses `VS_OPENROUTER_MODEL`, default `anthropic/claude-haiku-5.5`, budget cap `$0.25` / `180 s`).
  2. Optionally prepare a JSON list `sources.json` of `[{"id": "e1", "title": "...", "url": "...", "text": "..."}]` with unique non-empty IDs.
  3. Run `video-studio scout "<topic>" [--evidence sources.json] [--limit N]`.
  4. `scout_niches()` prompts OpenRouter for structured JSON niches, drops any niche whose `why` contains numeric figures absent from `topic` + `evidence` (`dropped_unsupported`), strips unknown `evidence_ids`, sorts sourced niches ahead of unsourced niches by citation count, and prints plain-text ranked lines (`From: [<id>] <title>` or `From: nothing yet - untested idea`).
- **Success signal**:
  - Exit code `0` and ranked plain-text niche report printed to stdout.
- **Failure modes & product reporting**:
  - Missing `VS_OPENROUTER_API_KEY` -> stderr `Scout can't start yet: add your OpenRouter key to .env as VS_OPENROUTER_API_KEY, then try again.` (exit `1`).
  - Blank topic -> stderr `Give scout a topic, for example: video-studio scout "sleep tips"` (exit `1`).
  - Missing/invalid JSON/non-list/missing `id`/duplicate `id` in `--evidence` file -> stderr plain-language `ScoutError` (exit `1`).
  - OpenRouter `ProviderError` -> stderr `Scout could not finish: <err>. Try again in a minute.` (exit `1`).
- **Automated coverage**:
  - **GAP**: `video-studio scout` has no coverage in `scripts/e2e_journeys.py` or `web/e2e/*.spec.ts` (covered only in unit tests `tests/test_scout.py`).

---

## J16. DaVinci Resolve Handoff & Studio Render Finishing

- **Persona**: macOS post-production operator probing a local DaVinci Resolve Studio installation, exporting timeline cuts (`fcpxml`/`otio`/`edl`), or enabling optional local Resolve finishing on Studio renders.
- **Entry points**:
  - Local macOS CLI probes (`src/video_studio/resolve_bridge.py`, `resolve_api_catalog.py`): `uv run python -m video_studio.resolve_bridge [--interpreter ...]`, `uv run python -m video_studio.resolve_api_catalog [--compare <pyi_path>]`
  - Timeline handoff export: `GET /v1/studio/projects/{project_id}/timeline?format=fcpxml|otio|edl`, MCP `export_timeline`, and Studio render job bundle (`edit.fcpxml`, `edit.otio`, `edit.edl`)
  - Optional Studio finisher (`src/video_studio/resolve_finish.py`, `docs/RESOLVE.md`): worker env `VS_RESOLVE=true` on `POST /v1/studio/projects/{project_id}/render`
  - Experimental unwired modules: `resolve_mcp_adapter.py`, `resolve_timeline_plan.py`, `resolve_timeline_executor.py`, `resolve_journal.py`, `resolve_worker.py` (none exposed over HTTP, CLI, or MCP).
- **Numbered steps**:
  1. **Probe local Resolve Studio**: Start DaVinci Resolve Studio on macOS with external local scripting enabled -> run `uv run python -m video_studio.resolve_bridge` (returns version JSON without opening/mutating projects) and `uv run python -m video_studio.resolve_api_catalog` (inventories installed stub methods).
  2. **Export cut for NLE handoff**: After editing a Studio project (`/v1/studio/projects/{id}/edits`), download `GET /v1/studio/projects/{id}/timeline?format=fcpxml` (or `otio`/`edl`) or fetch `edit.fcpxml` from a `POST .../render` job's `/files` bundle. Note (`docs/AGENT_API.md`): **UNCONFIRMED in live desktop NLEs** — FCPXML/OTIO exports are verified by parser and frame arithmetic tests, not opened in live DaVinci Resolve, Premiere, or Final Cut.
  3. **Optional Resolve render finishing (`VS_RESOLVE=true`)**: When `POST /v1/studio/projects/{id}/render` runs, the worker always renders `output.mp4` with `ffmpeg` first, then (if `VS_RESOLVE=true`) imports `edit.fcpxml` into a disposable Resolve project and replaces `output.mp4` only if Resolve's output passes duration/dimension checks (`result.finisher = "resolve"`). Note (`docs/RESOLVE.md`): covered by fake Resolve driver tests, **UNCONFIRMED by a live Resolve render test**.
- **Success signal**:
  - `resolve_bridge` exits `0` with version JSON; `GET .../timeline?format=fcpxml` returns `200` XML; Studio render with `VS_RESOLVE=true` records `result.finisher` (`"resolve"` or `"ffmpeg"` with `finisher_reason`).
- **Failure modes & product reporting**:
  - Resolve not installed, not running, or scripting disabled -> `python -m video_studio.resolve_bridge` exits nonzero with JSON error.
  - Resolve unavailable, fails, or times out during `VS_RESOLVE=true` Studio render -> job **keeps the `ffmpeg` `output.mp4` and still succeeds**, setting `result.finisher = "ffmpeg"` and `result.finisher_reason`.
  - Experimental `TimelineExecutor` rejects mutations by default; Resolve editing is intentionally blocked from multi-tenant exposure (see blockers in `docs/RESOLVE_HANDOFF.md`).
- **Automated coverage**:
  - **GAP**: None of `resolve_bridge`, `resolve_api_catalog`, Studio `timeline` export, or `VS_RESOLVE=true` finishing is covered in `scripts/e2e_journeys.py` or `web/e2e/*.spec.ts` (covered in `tests/test_resolve_*.py` and `tests/test_studio_*.py`).

---

## J17. Operator Journeys: Deploy, Backup/Restore & Monitoring (`deploy/server/README.md` & `docs/OPERATIONS.md`)

- **Persona**: Production infrastructure / SRE operator managing the Hetzner CAX21 (`arm64`) server (`HetznerVS`, `/opt/video-studio`, `https://studio.medicalrxlab.com` / `https://aividio.com`).
- **Entry points**:
  - Release & deploy: `scripts/release.sh <X.Y.Z> [--server-only|--app-only|--skip-gate]`, `/opt/video-studio/vs-deploy.sh <tag>`, `scripts/sync_effects.sh [--dry-run]`
  - Backup & restore: `/opt/video-studio/vs-backup.sh` (`vs-backup.timer` at `03:30 UTC`), `pg_restore`, local/Compose `scripts/backup.sh <dest_dir>` and `scripts/restore.sh <backup_dir> --yes`
  - Monitoring, logs & ledger ops: `GET /health`, `GET /ready`, `GET /metrics`, Cloudflare Worker `video-studio-uptime` (`/status`, `/heartbeat`), Prometheus (`127.0.0.1:9090`), Alertmanager, `vs-container-metrics.timer`, `vs-reboot-metric.sh`, Sentry (`VS_SENTRY_DSN`), nginx/docker `X-Request-ID` logs, `video-studio agent-costs`, `video-studio agent-reconcile`
- **Numbered steps**:
  1. **17A — Release & health-checked deploy with auto-rollback**:
     - On clean, synced `main` with matching version in `pyproject.toml` and `src/video_studio/__init__.py`, run `scripts/release.sh <X.Y.Z> [--server-only]`.
     - Runs `scripts/gate.sh --web`, builds `linux/arm64` images `video-studio-api:<X.Y.Z>` and `video-studio-web:<X.Y.Z>`, streams `docker save | gzip | ssh HetznerVS 'gunzip | docker load'`, copies `compose.prod.yaml` + `vs-deploy.sh`, and executes `/opt/video-studio/vs-deploy.sh <X.Y.Z>`.
     - `vs-deploy.sh` acquires `flock -n` on `/opt/video-studio/.deploy.lock`, saves `compose.prod.<tag>.yaml`, starts `postgres` + `redis`, runs pre-migration `/opt/video-studio/vs-backup.sh` (RPO 0 before schema change), runs forward-only `alembic upgrade head` (`migrate` profile), switches `api`, `worker`, and `web` to `<tag>`, and polls up to `180 s` for:
       1. `http://127.0.0.1:8080/ready` -> `200`,
       2. `http://127.0.0.1:3100/login` -> `200`,
       3. `http://127.0.0.1:3100/` -> `307` (verifies Next.js auth proxy, not just prerendered `/login`),
       4. `video-studio-worker-1` `Running == true` and `RestartCount == 0`.
     - On success, writes `<tag>` to `/opt/video-studio/CURRENT_TAG`, verifies external `$SERVER_URL/ready`, optionally builds/notarizes macOS DMG + `unset GITHUB_TOKEN && gh release create`, and pushes git tag `v<X.Y.Z>`.
     - Optional FilmFusion effects sync: `scripts/sync_effects.sh --dry-run` then `scripts/sync_effects.sh` -> copies assets before manifest into `/opt/video-studio/effects` -> restart `worker`.
  2. **17B — Nightly verified backup & restore**:
     - Production `vs-backup.timer` (`03:30 UTC`) runs `/opt/video-studio/vs-backup.sh`: dumps `pg_dump -U video -d video_studio -Fc --no-owner` to `/var/backups/video-studio/video_studio-<UTC>.dump` (`0600`) + `.sha256`, boots disposable `postgres:17-alpine` container, runs `pg_restore`, verifies `tenants`, `jobs`, and `api_keys` row counts (`restored <= live` and non-empty), removes disposable container, and atomically writes `vs_backup_last_success_timestamp_seconds` to `/var/lib/node_exporter/textfile/vs_backup.prom`. Whole disk (including `/data` media) is covered by Hetzner daily server backups (7 kept).
     - Production DB restore: `docker compose -f compose.prod.yaml exec -T postgres pg_restore -U video -d video_studio --clean --no-owner < <dump>`.
     - Local/Compose full backup & restore: `scripts/backup.sh <dest_dir>` writes `<UTC>/{db.dump,data.tar.gz,MANIFEST.json}` with SHA-256 checksums and Alembic revision; `scripts/restore.sh <backup_dir> --yes` verifies SHA-256s, stops `api` + `worker`, restores Postgres + `/data`, and restarts `api` + `worker`.
  3. **17C — Monitoring, alerting, request tracing & operator cost reconciliation**:
     - Readiness & metrics: `GET /ready` checks `database`, `redis`, `storage` writability, and `VS_ENV=production` config invariants (`VS_SIGNING_SECRET >= 32` chars, HTTPS non-loopback `VS_PUBLIC_BASE_URL`, `VS_METRICS_TOKEN` set, `VS_STRIPE_WEBHOOK_SECRET` set when Stripe key set); Prometheus scrapes `GET /metrics` with `Bearer <VS_METRICS_TOKEN>`.
     - Multi-layer alerts: Prometheus + Alertmanager (`deploy/server/monitoring/rules.yml`, `deploy/prometheus/alerts.yml`: `APIDown`, `High5xxRate`, `SlowRequests`, `QueueBacklog`, `JobsFailing`, `NoWorkers`, `BackupStale` > 30 h, `HostDiskSpaceLow`, `RebootPending`) emails via Resend (`studio@medicalrxlab.com`); Alertmanager posts 5-min `Watchdog` heartbeat to Cloudflare Worker `video-studio-uptime` (which also probes `/ready` every 5 min and emails after 2 failed runs or 15 min missing heartbeat); Sentry captures scrubbed exceptions (`VS_SENTRY_DSN`).
     - Request tracing: correlate nginx `/var/log/nginx/video-studio.access.log` and `docker logs video-studio-api-1` via shared `X-Request-ID`.
     - Operator Claude spend reconciliation: `docker exec video-studio-api-1 video-studio agent-costs [--month YYYY-MM]` lists total server spend and `to_reconcile` uncertain reservations; `video-studio agent-reconcile <entry_id> --usd <actual> --note "..."` settles an entry.
- **Success signal**:
  - Deploy: `vs-deploy.sh` logs `deployed <tag>`, `CURRENT_TAG` updated, `$SERVER_URL/ready` returns `200 {"status": "ok", "database": "ok", "redis": "ok", "storage": "ok", "config": "ok"}`.
  - Backup: `vs-backup.sh` logs `backup ok: ...` and advances `vs_backup_last_success_timestamp_seconds`; `scripts/restore.sh` prints `restore ok: <N> jobs, revision <rev>`.
  - Monitoring: `https://video-studio-uptime.connorodea.workers.dev/status` green, Prometheus `/alerts` has only `Watchdog` firing.
- **Failure modes & product reporting**:
  - `release.sh` preflight failures (not on `main`, dirty tree, out of sync with `origin/main`, existing `vX.Y.Z` tag, mismatched `pyproject.toml`/`__init__.py` version, missing Apple signing/notary profile, or failing `gate.sh --web`) -> exits nonzero before touching production server.
  - `vs-deploy.sh` concurrent deploy -> `flock` exits `1` (`"another deploy is running"`); missing Docker image -> exits `1`; 180 s health check failure -> automatically rolls `api`, `worker`, and `web` back to previous tag's `compose.prod.<previous>.yaml` and exits `1` (if rollback also fails health check, logs `rollback to <previous> is unhealthy too`).
  - `vs-backup.sh` verification mismatch -> logs `VERIFY FAILED`, exits `1`, does **not** update `vs_backup.prom` -> triggers `BackupStale` alert after 30 h. `scripts/backup.sh` failure -> writes `<OUT>/FAILED` file so `scripts/restore.sh` refuses incomplete backups (`exit 1`); `restore.sh` without `--yes` exits `2`.
  - `VS_ENV=production` bad config -> API refuses to start naming all invalid env vars (without quoting secret values), or `GET /ready` returns `503 {"status": "degraded", "config": "bad", "config_problems": [...]}`. `GET /metrics` with unset `VS_METRICS_TOKEN` -> `503`; wrong/missing token -> `401`.
- **Automated coverage**:
  - `scripts/e2e_journeys.py`: `J1 onboarding` (`GET /health` -> `200`).
  - `web/e2e/dashboard.spec.ts`: `settings ... shows server health` (`/settings` reads `/health` + `/ready` and shows `Online` + version).
  - **GAP**: `/ready` degraded/production-config states, `/metrics` auth (`401`/`503`/`200`), `vs-deploy.sh` deploy + rollback, `vs-backup.sh` / `scripts/backup.sh` + `scripts/restore.sh`, and `agent-costs` / `agent-reconcile` have no coverage in `scripts/e2e_journeys.py` or `web/e2e/*.spec.ts` (note: `scripts/e2e_edge.py --chaos` tests DB/Redis/worker crash recovery when run manually).

---

## Automated E2E Coverage Gaps (`scripts/e2e_journeys.py` & `web/e2e/*.spec.ts`)

| Journey | Gap | Suggested test |
|---|---|---|
| **J01 Tenant & API Key Onboarding** | `POST /v1/keys`, `POST /v1/keys/{id}/rotate`, `POST /v1/keys/{id}/revoke` (`confirm_self` & last-key `409`), and CLI `login`/`doctor`/`keys` are not tested in `e2e_journeys.py` or `web/e2e`. | Extend `scripts/e2e_journeys.py` `J1` to create a second key (`201`), revoke without `confirm_self` (`409`), rotate the new key (`201`), verify old key gets `401`, and revoke the rotated key (`200`). |
| **J02 Topic to Video (Batches, Experiments, Fonts, Catalog, GraphQL)** | `POST /v1/batches`, `POST /v1/experiments` + `/observations`, `POST /v1/caption-fonts`, `/v1/catalog/*`, and `/v1/graphql` have no coverage in `e2e_journeys.py` or `web/e2e`; `web/e2e/dashboard.spec.ts:60` checks heading `"Jobs"` whereas `web/app/(app)/page.tsx:150` renders `"Recent jobs"`. | Add batch, experiment->recommendation, custom TTF upload, catalog, and `/v1/graphql` query/mutation checks to `scripts/e2e_journeys.py`; reconcile heading assertion in `web/e2e/dashboard.spec.ts`. |
| **J03 Own Script & Script Drafts** | Draft list/delete (`GET/DELETE /v1/drafts`), `409` edit/re-render lock after rendering a draft, and malformed `[note]` / `<break>` markup `422` refusals are untested in E2E. | Add draft lifecycle (`POST -> PATCH -> render -> 409 PATCH -> DELETE`) and malformed script markup `422` assertions to `scripts/e2e_journeys.py` `J3`/`J4`. |
| **J04 Caption an Uploaded Video** | Resumable chunk recovery (`409` + `Upload-Offset`), `GET/DELETE /v1/uploads`, B-roll library (`POST/GET/DELETE /v1/assets`), and `video-studio record` have no E2E coverage. | Extend `scripts/e2e_journeys.py` `J9` to send 2 chunks with a deliberate wrong `Upload-Offset` replay (`409`), upload/list/delete a small MP4 B-roll asset (`/v1/assets`), and test `DELETE /v1/uploads/{id}`. |
| **J05 Voiceover Upload & Voicebox** | Direct API/CLI audio voiceover upload (`POST /v1/uploads` `.wav`/`.mp3` + `POST /v1/jobs` `voiceover_upload_id`) is missing from `e2e_journeys.py`; Mode 2 HTTPS Voicebox job render requires external `E2E_VOICEBOX_URL`. | Add synthetic `espeak-ng`/`ffmpeg` WAV upload + `voiceover_upload_id` job render + `ffprobe` check to `scripts/e2e_journeys.py` `J9`. |
| **J06 Edits, Exports & Translations** | `POST /v1/jobs/{id}/translations` has zero browser E2E tests and only hits `422` in `e2e_journeys.py` `J10`; `J10` also sends `{}` to `/exports` and `/edits` (triggering `422` instead of rendering child jobs). | Fix `scripts/e2e_journeys.py` `J10` to send valid `{"preset": "square"}`, `{"captions": [{"index": 0, "text": "Edited"}]}`, and `{"language": "es", "captions": [...]}` (matching cue count), wait for all three child jobs to reach `succeeded`, and add a Playwright spec in `web/e2e/dashboard.spec.ts` for `TranslateCaptions`. |
| **J07 Channels, Presets, Brand Kits & Pilots** | Channel config versioning (`PATCH /v1/channels/{id}`, `GET .../versions/{v}`), `brand_kit` precedence (`request > preset > brand_kit > channel`), preset `PATCH`/`DELETE`, and `pilot`/`pilot-register` lack E2E tests; no web UI exists. | Expand `scripts/e2e_journeys.py` `J7` to patch channel config (`version == 2`), fetch `versions/1`, create a `brand_kit`, verify option precedence in `JobOut.options`, and delete the preset. |
| **J08 Publications** | Only `GET /v1/publications` is called in `e2e_journeys.py`; `create -> submit -> edit (version bump) -> approve -> cancel` and `reconcile`/`resolve` + YouTube credential binding have no E2E coverage; live YouTube OAuth (`TASK-0002`) is unconfirmed. | Add API state-machine journey (`POST /v1/publications -> submit -> PATCH -> stale approve 409 -> current approve 200 -> cancel 200`) to `scripts/e2e_journeys.py` `J8`, plus a mocked-YouTube worker upload + `reconcile` integration test. |
| **J09 Webhooks** | Only `POST /v1/webhooks/secret` is called in `e2e_journeys.py`; job webhook delivery, `X-VS-Signature` HMAC verification, retry/failure state, SSRF refusal, and `GET /v1/jobs/{id}/webhook` are untested in E2E. | Spin up a local test HTTP listener (or test SSRF refusal + `GET /v1/jobs/{id}/webhook` delivery state) in `scripts/e2e_journeys.py` `J8` and assert valid `X-VS-Signature`. |
| **J10 Billing, Plan Limits & Quotas** | Concurrency `429` (`Retry-After: 30`), monthly render/LLM quota `429`, `POST /v1/billing/portal` (`409` before checkout), and signed `POST /v1/billing/webhook` plan transitions are missing from `e2e_journeys.py` and `web/e2e`; no web UI exists for Stripe checkout/portal. | Add `POST /v1/billing/portal` (`409`), signed `POST /v1/billing/webhook` (`400` bad sig, `200` valid sig when secret configured), and free-plan concurrency `429` checks to `scripts/e2e_journeys.py` `J8`. |
| **J11 Purge & Retention** | Source/voiceover upload cascade deletion on `purge`, `409` refusal when a `StudioProject` references the job, and 24h/7d upload TTL sweeps are not tested in E2E. | Extend `scripts/e2e_journeys.py` `J9` to purge the finished upload-caption job and assert `GET /v1/uploads/{uid}` is `deleted` (and test `409` purge block when a `/v1/studio/projects` row exists). |
| **J12 Creator Pipeline & `/v1/studio/*`** | Zero coverage of `/v1/studio/*`, `/v1/clips/suggest`, and `video-studio-creator` in `e2e_journeys.py` and `web/e2e`; live Postiz social delivery is unconfirmed. | Add a `J11 studio` section to `scripts/e2e_journeys.py` covering `POST /v1/studio/media -> transcribe -> transcript -> edits -> undo -> render -> clips -> timeline` and `POST /v1/clips/suggest`, plus a CLI E2E test for `video-studio-creator prepare` + `review` against a fake Postiz server. |
| **J13 Agents (CLI `ask`, MCP & Fish WhatsApp)** | Dashboard `/agent/*` is well covered in `web/e2e/agent*.spec.ts`, but CLI `video-studio ask`, `video-studio-mcp` stdio tools, and `/v1/fish-agent/*` + `/v1/research` have zero coverage in `e2e_journeys.py` or `web/e2e`. | Add `/v1/agent/status`, `/v1/fish-agent/status`, `/v1/fish-agent/session` (`503` when unconfigured), `/v1/fish-agent/action` (`409` without `confirm` on grant-required tool), and HMAC-checked `/v1/fish-agent/webhooks/events` to `scripts/e2e_journeys.py`, plus a stdio subprocess smoke test for `video-studio-mcp`. |
| **J14 Commissioning** | Zero coverage of `/v1/commissioning/*` and `video-studio commissioning` in `e2e_journeys.py` and `web/e2e`. | Add a `commissioning` section to `scripts/e2e_journeys.py` exercising `POST /runs` (`synthetic-sufficient` & `synthetic-insufficient` shortfall), `revise -> submit -> approve -> brief -> idempotent dispatch -> receipt`. |
| **J15 Faceless Niche Scout** | Zero E2E coverage of `video-studio scout` (unit-tested only). | Add a CLI smoke test invoking `video-studio scout` without key (verifying actionable error + exit `1`) and with a local mock OpenRouter endpoint + `--evidence` JSON. |
| **J16 DaVinci Resolve Handoff** | Zero E2E coverage of `resolve_bridge`, `resolve_api_catalog`, Studio `timeline` export, or `VS_RESOLVE=true` fallback; FCPXML/OTIO import and live Resolve renders are unconfirmed in real Resolve. | Add `GET /v1/studio/projects/{id}/timeline?format=fcpxml` XML validation to `scripts/e2e_journeys.py` and an opt-in macOS `@pytest.mark.live` test importing `edit.fcpxml` into a disposable Resolve Studio project. |
| **J17 Operator Journeys (Deploy, Backup, Monitoring)** | `/ready` (ok + degraded), `/metrics` (`401`/`503`/`200`), `scripts/backup.sh` + `scripts/restore.sh`, `vs-deploy.sh` rollback, and `agent-costs`/`agent-reconcile` are absent from `e2e_journeys.py` and `web/e2e`. | Add `GET /ready` (`200`), `GET /llms.txt` (`200`), and `GET /metrics` (`401`/`503`) to `scripts/e2e_journeys.py` `J1`, and add a Docker-compose smoke test script exercising `scripts/backup.sh` -> `scripts/restore.sh --yes`. |
