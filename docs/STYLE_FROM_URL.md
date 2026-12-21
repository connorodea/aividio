# Style from URL: Custom Video Templates from Any Reference URL

Paste a public YouTube, TikTok, Instagram, or direct HTTPS video URL and let Video Studio's coordinated analysis agents inspect it and synthesize a reusable, editable **VS-08-008 custom video template** (`POST /v1/templates/from-url`).

## Architecture & Resumable Stages

Each Style-from-URL request creates a linked `Job(kind="style_from_url")` and durable `StyleFromUrlJob` record with four resumable stages and live progress events (persisted in `GET /v1/templates/from-url/{id}/events` and streamed over Redis SSE `GET /v1/jobs/{job_id}/events`):

```mermaid
flowchart LR
  U[User pastes URL] --> F[Stage 1: fetch\nVS-15-001 yt-dlp + JS runtime\n429/403 backoff + SSRF guard\nFallback -> partial profile]
  F --> A[Stage 2: analyze\n6 Parallel Agents]
  subgraph Parallel Agents
    A1[Pacing, Geometry,\nTransitions & Motion]
    A2[Audio BPM, Energy,\nDucking & SFX]
    A3[Narration WPM\nCaptions / faster-whisper]
    A4[Caption Style & Overlays\nTesseract OCR + Color]
    A5[Palette, Grade &\nB-roll vs Talking-head]
    A6[Hook 3s/10s,\nStructure & CTA]
  end
  A --> A1 & A2 & A3 & A4 & A5 & A6
  A1 & A2 & A3 & A4 & A5 & A6 --> S[Stage 3: synthesize\nVS-08-008 Template Draft\nField Citations + Defaults\nStoryboard Skeleton + Report]
  S --> P[Stage 4: preview\n540x960 PNG Frame +\n10-15s Placeholder MP4]
  P --> E[Review / Edit / Rename / Re-run]
  E --> Save[Save as Custom Template\nVS-08-008 Catalog]
```

## Safety, Provenance & Quotas

- **Analysis-only provenance (`reference-analysis-only`)**: Downloaded media lives strictly inside a tenant-scoped temporary scratch directory (`<data_dir>/tenants/<tenant_id>/intel/style-from-url-scratch/<id>/`) with a TTL (`VS_STYLE_FROM_URL_MEDIA_TTL_S`, default `1800`s). Scratch media is deleted immediately after `analyze` completes (and swept on expiry by the worker's `periodic_pass`). It is **never** used as footage in renders (`Provenance.require_renderable()` blocks any `reference-analysis-only` asset).
- **SSRF & allow-list guards**: Platform URLs (YouTube, TikTok, Instagram) are canonicalized through VS-15-001 `reference_download.page_url` and checked against the operator blocklist; direct URLs require public HTTPS verified via `providers/netguard.py` (blocking loopback, RFC1918, link-local, and NAT64/IPv4-mapped internal addresses).
- **JS runtime & retry/fallback**: When `deno`, `node`, or `bun` is installed, yt-dlp runs with `--js-runtimes <runtime>` for YouTube challenges and retries `429`/`403`/transient errors with exponential backoff. If media download still fails, the stage falls back to metadata + captions + thumbnails and marks `completeness: "partial"` with an explicit `fallback_reason`.
- **No invented values**: Every field on the synthesized template draft carries a `field_citations` entry naming the exact measurement and rule that produced it. Unmeasured fields stay at canonical `Template` / `CaptionStyle` defaults (`is_default: true`) and are flagged in `unmeasured_defaults`.
- **Draft-tier quota & tenant isolation**: Runs deterministically with `paid_model_calls: 0` (zero paid LLM/image calls). Per-tenant daily quotas (`VS_STYLE_FROM_URL_DAILY_QUOTA_FREE=5`, `PRO=30`, `BUSINESS=100`) return `429` with `Retry-After`. Every route requires `TenantId` and returns `404` on cross-tenant access.

## REST API

| Method & Path | Purpose |
|---|---|
| `POST /v1/templates/from-url` | Queue a Style-from-URL job (`{url, name?, render_sample?}`, supports `Idempotency-Key`, returns `202`) |
| `GET /v1/templates/from-url` | List this tenant's Style-from-URL jobs |
| `GET /v1/templates/from-url/{id}` | Inspect stage status, progress, draft template, and preview URLs (`?wait_s=0..30`) |
| `GET /v1/templates/from-url/{id}/events` | Ordered stage & parallel-agent progress events |
| `GET /v1/templates/from-url/{id}/report` | Full measured profile, `field_citations`, `unmeasured_defaults`, `storyboard_skeleton`, `format_profile`, and `report_markdown` |
| `PATCH /v1/templates/from-url/{id}` | Edit/rename any template field or storyboard slot; regenerates preview PNG |
| `POST /v1/templates/from-url/{id}/save` | Save draft as a tenant-owned VS-08-008 custom template (`201`) |
| `POST /v1/templates/from-url/{id}/rerun` | Re-run from any resumable stage (`fetch`, `analyze`, `synthesize`, or `preview`, returns `202`) |
| `GET /v1/templates/from-url/{id}/preview.png` | Deterministic 540×960 PNG preview frame |
| `GET /v1/templates/from-url/{id}/sample.mp4` | Playable 10–15 s 1080×1920 placeholder sample MP4 |
| `DELETE /v1/templates/from-url/{id}` | Delete Style-from-URL job and purge cached artifacts |

## CLI

```bash
# Create and wait for a Style-from-URL custom template draft
video-studio templates from-url "https://www.youtube.com/watch?v=dQw4w9WgXcQ" --name "Punchy Explainer" --wait --json

# Inspect status, stage events, and measured style report
video-studio templates from-url-list --json
video-studio templates from-url-status <style_job_id> --events --json
video-studio templates from-url-report <style_job_id> --markdown

# Edit any field, download preview/sample, save as a reusable custom template, or re-run from a stage
video-studio templates from-url-edit <style_job_id> --name "My Custom Look" --text-color "#FFE600" --wpm 170 --json
video-studio templates from-url-preview <style_job_id> --sample --out sample.mp4 --json
video-studio templates from-url-save <style_job_id> --id my-custom-look --json
video-studio templates from-url-rerun <style_job_id> --from-stage synthesize --wait --json
video-studio templates from-url-delete <style_job_id> --yes --json
```

## MCP Tools

`create_template_from_url`, `list_templates_from_url`, `get_template_from_url`, `get_template_from_url_events`, `get_template_from_url_report`, `update_template_from_url`, `save_template_from_url`, `rerun_template_from_url`, `delete_template_from_url`.

## Web UI Flow

Visit `/templates/from-url` in the web app (`web/app/(app)/templates/from-url/page.tsx`) to paste a URL, watch stage-by-stage progress, inspect the measured palette/pacing/BPM/captions/storyboard report and 12 s sample player, edit any template field, re-run from any stage, and save directly into the custom templates catalog.
