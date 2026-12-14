# Internet Clip Sourcing & Fair-Use Guardrails

Video Studio's **ClipSourcer** enables AI agents and operators to find, segment-fetch, verify, and integrate internet video clips into real-time commentary, news, sports, product, and explainer videos while defaulting to **transformative commentary (fair use)** guardrails with full provenance, audit logging, and takedown controls.

## How It Works

```
Brief / Breaking Topic (or VS-09-008 Trend Report)
  │
  ├─► 1. Research (reuses VS-12-005 ResearchSource)
  ├─► 2. Multi-source clip search & ranking (official APIs first)
  ├─► 3. Segment-only fetch (yt-dlp --download-sections / ffmpeg trim)
  │       • SSRF guard (providers/netguard.py)
  │       • Blocked-source check & DRM refusal (no DRM circumvention)
  │       • Registered in tenant media library with full provenance + SHA-256
  ├─► 4. Use-mode classification (`licensed` vs `fair_use_excerpt`)
  ├─► 5. Storyboard draft merged with original narration + attribution overlays
  ├─► 6. Guardrail validation (RFC 6901 JSON-pointer errors naming rule & setting)
  ├─► 7. Human approval gate (`awaiting_approval`, bound to `content_hash`)
  └─► 8. Render (RenderSpec v1 / canonical 9:16 Timeline + captions + attribution)
```

Real-time mode (`POST /v1/clips/plans/realtime` or `video-studio clips plan create --trend-report-id <uuid>`) triggers directly from a saved VS-09-008 trend report or a breaking topic, producing a guardrail-validated commentary draft parked at the human approval gate.

## Supported Sources (Official APIs First)

ClipSourcer queries official, structured APIs first and ranks candidates by relevance, recency, quality, and license preference:

| Adapter | Source | Typical License Detected | Use Mode |
|---|---|---|---|
| `youtube_cc` | YouTube Data API v3 (`videoLicense=creativeCommon`) | `cc-by` | `licensed` |
| `wikimedia` | Wikimedia Commons MediaWiki API (`filetype:video`) | `cc-by`, `cc-by-sa`, `cc0`, `public_domain` | `licensed` |
| `public_domain` | Government / NASA Images & Video API | `public_domain` | `licensed` |
| `internet_archive` | Internet Archive Advanced Search (`mediatype:movies`) | `public_domain`, `cc0`, `cc-by`, or `standard` | `licensed` or `fair_use_excerpt` |
| `pexels` / `pixabay` | Tenant/server stock library APIs (when keys exist) | `licensed_stock` | `licensed` |
| `youtube` | YouTube Data API v3 (standard search) | `standard` | `fair_use_excerpt` |
| `web_video` | Explicit public HTTPS web video pages (optional fallback) | detected or `unknown` | `fair_use_excerpt` |

Every fetched clip is registered in the tenant media library (`POST /v1/clips/sources/fetch`) with full provenance:
`source_url`, `domain`, `platform`, `channel_owner`, `title`, `license_detected`, `use_mode`, `attribution_text`, `fetched_at`, `segment_in_ms`, `segment_out_ms`, `duration_ms`, `source_duration_ms`, `sha256`, `media_id`, and `upload_id`.

DRM-protected streams (Widevine, FairPlay, PlayReady, encrypted manifests) are always refused; Video Studio never performs DRM circumvention.

## Use-Mode Classification & Guardrail Defaults

- **`licensed`** (`cc-by`, `cc-by-sa`, `cc0`, `public_domain`, `licensed_stock`): normal editorial use with required creator/source attribution (mandatory for `cc-by` / `cc-by-sa`).
- **`fair_use_excerpt`** (`standard`, `unknown`): subject to per-tenant transformative-commentary guardrails.

### Default Tenant Guardrail Policy (`GET/PUT /v1/clips/policy`)

| Setting | Default | Rule Enforced |
|---|---|---|
| `max_excerpt_seconds` | `10.0` | Each unlicensed excerpt must be `<= 10 s` (`fair_use_max_excerpt_seconds`). |
| `max_unlicensed_ratio` | `0.30` | Total unlicensed footage must be `<= 30%` of total video runtime (`fair_use_max_unlicensed_ratio`). |
| `require_commentary_overlay` | `true` | Every unlicensed excerpt must be overlaid or interleaved with original narration, captions, or commentary (`fair_use_commentary_required`). |
| `require_attribution_overlay` | `true` | On-screen attribution naming the channel/source must appear during each excerpt (`fair_use_attribution_required`). |
| `block_full_length_reposts` | `true` | Rejects excerpts covering `>= max_source_coverage_ratio` (default `50%`) or `>= 90%` of the source video (`fair_use_no_full_repost`). |
| `block_music_only` | `true` | Rejects audio-only or music-only clips (`fair_use_no_music_only`). |
| `allow_web_video_fallback` | `true` | Enables SSRF-guarded general web video page inspection when explicitly supplied. |
| `human_approval_required` | `true` | Storyboard plans park at `awaiting_approval` until approved with matching `content_hash`. |

Every policy change via `PUT /v1/clips/policy` is recorded in an immutable per-tenant audit trail (`GET /v1/clips/policy/audit`) capturing `changed_by`, `reason`, `before`, `after`, and timestamp.

Validation (`POST /v1/clips/validate` and `POST /v1/renders/validate`) rejects any storyboard draft or `RenderSpec` v1 that violates a guardrail, takedown, blocked source, or likeness rule, returning RFC 6901 JSON pointers (e.g. `/scenes/1/duration_ms`, `/tracks/0/clips/1`) naming both the violated `rule` and the `setting` to change.

### Real-Person Likeness Safety

Showing real people from sourced news, sports, or public-event footage as part of commentary is permitted. However, **deepfakes, face-swaps, voice-cloning, or synthetic lip-sync overrides derived from sourced clips are blocked** (`likeness_manipulation_disallowed`) unless a verified `ConsentAttestation` is supplied (reusing Video Studio's consent checks from `video_studio.dubbing` / `video_studio.tools`).

## Takedown Process & Blocked Sources

When a rights holder requests removal or a source should no longer be used:

1. **Record takedown** via `POST /v1/clips/sources/takedown` (or `video-studio clips takedown --clip-id <uuid> --reason "..." --yes --json`). You can target a `clip_id`, exact `source_url`, `channel_owner`, or `domain`.
2. **Immediate effects**:
   - Marks all matching tenant `sourced_clips` rows as `taken_down = true` (non-overridable block on all future storyboard approvals and `RenderSpec` validations).
   - Adds the source to the tenant's **blocked-source list** (`/v1/clips/blocked-sources`) so future searches filter it out and future fetches return HTTP `403`.
   - Scans the tenant's existing `jobs` and `publications` and appends a `takedown_flags` audit entry to every job and published video that referenced the source, returning `flagged_job_ids` and `flagged_publication_ids` for follow-up removal/unlisting on external platforms.
3. **Audit & review**: Inspect history via `GET /v1/clips/takedowns` and manage manual blocks via `GET/POST/DELETE /v1/clips/blocked-sources`.

## Plain Risk Note

> **Fair use is decided case by case, not by software.**
>
> Video Studio's default guardrails (short excerpts `<= 10 s`, total unlicensed footage `<= 30%`, required original narration/commentary, on-screen attribution, no full reposts, no music-only clips) are designed to support transformative news/commentary workflows, **not** to serve as legal advice or a legal guarantee.
>
> - Copyright law varies by jurisdiction (e.g. U.S. fair use vs. EU/UK fair dealing).
> - Automated platform enforcement systems (such as YouTube Content ID, TikTok audio/video matching, and Instagram Rights Manager) frequently claim, demonetize, geo-block, or issue copyright strikes on unlicensed clips **even when a human court might consider the video fair use**.
> - Prefer Creative Commons (`youtube_cc`, `wikimedia`), public-domain/government (`public_domain`, `internet_archive`), or licensed stock (`pexels`, `pixabay`) clips whenever possible, and act promptly on takedown notices using the takedown endpoint above.

## Surfaces Reference

- **REST API**: `/v1/clips/sources/search`, `/v1/clips/sources/fetch`, `/v1/clips/sources`, `/v1/clips/sources/{clip_id}`, `/v1/clips/sources/takedown`, `/v1/clips/takedowns`, `/v1/clips/blocked-sources`, `/v1/clips/policy`, `/v1/clips/policy/audit`, `/v1/clips/validate`, `/v1/clips/plans`, `/v1/clips/plans/realtime`, `/v1/clips/plans/{plan_id}/approve`, `/v1/clips/plans/{plan_id}/reject` (all require tenant auth; cross-tenant resources return `404`).
- **CLI**: `video-studio clips search|fetch|list|takedown|policy|plan` (all support `--json` and `--yes`).
- **MCP**: `clip_sources_search`, `clip_sources_fetch`, `clip_sources_list`, `clip_source_get`, `clip_sources_takedown`, `clip_policy_get`, `clip_policy_update`, `clip_guardrails_validate`, `clip_plan_create`, `clip_plan_realtime`, `clip_plan_approve`.
- **Agent tools**: `clip_source_search`, `clip_source_fetch`, `clip_source_list`, `clip_source_plan`, `clip_source_realtime`, `clip_source_takedown`.
