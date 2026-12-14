# Video Studio MCP Server

`video-studio-mcp` exposes the Video Studio HTTP API as a Model Context Protocol (MCP) server so AI agents can drive end-to-end video production, word-based Studio editing, creative template rendering, uploads, drafts, presets, agent conversations/runs, and publishing as a full peer of the `video-studio` CLI.

Every tool delegates to the real HTTP API via `Client` using the caller's API key (`VS_API_URL` and `VS_API_KEY`, or `~/.config/video-studio/config.json` written by `video-studio login`). It holds no server-side privileges of its own: quotas, rate limits, and tenant isolation apply identically to REST and CLI callers.

## Installation & Transports

Install with the `mcp` extra:

```bash
uv tool install 'video-studio[mcp] @ <path-to-repo>'
```

### Stdio (default)

```bash
VS_API_URL=https://<your-server> VS_API_KEY=<api-key> video-studio-mcp
```

Claude Code:

```bash
claude mcp add video-studio \
  --env VS_API_URL=https://<your-server> \
  --env VS_API_KEY=<api-key> \
  -- video-studio-mcp
```

### Streamable HTTP (`--http`)

When `mcp>=1.20` is installed, `video-studio-mcp` also supports the MCP Streamable HTTP transport:

```bash
VS_API_URL=https://<your-server> VS_API_KEY=<api-key> \
  video-studio-mcp --http --host 127.0.0.1 --port 8765 --path /mcp
```

| Flag | Default | Description |
|---|---|---|
| `--http` | off (stdio) | Serve over Streamable HTTP instead of stdio |
| `--host` | `127.0.0.1` | Bind host for Streamable HTTP |
| `--port` | `8765` | Bind port for Streamable HTTP (`1..65535`) |
| `--path` | `/mcp` | Endpoint path for Streamable HTTP |
| `--stateless` | off | Run Streamable HTTP without server-side session state |
| `--json-response` | off | Return `application/json` instead of SSE streams |

## Structured Error Mapping

Every tool error returns an MCP `CallToolResult` with `isError=true`, JSON text in `content[0].text`, and the same object in `structuredContent`:

```json
{
  "error": {
    "code": "not_found",
    "message": "HTTP 404: job not found",
    "status": 404,
    "retryable": false
  }
}
```

When the API sends a `Retry-After` header, `error.retry_after` (seconds) is included.

| HTTP status / source | `error.code` | `retryable` | Notes |
|---|---|---|---|
| Missing credentials (`VS_API_KEY` / login) | `not_configured` | `false` | Set `VS_API_URL` and `VS_API_KEY` |
| Local input validation / missing file / unsafe path | `invalid_input` | `false` | Fix tool arguments or path |
| Network / `httpx.HTTPError` | `transport_error` | `true` | Transient connection failure |
| `400` | `bad_request` | `false` | |
| `401` | `unauthorized` | `false` | Invalid or revoked API key |
| `403` | `forbidden` | `false` | |
| `404` | `not_found` | `false` | Missing or other tenant's resource |
| `409` | `conflict` | `false` | State/revision/idempotency conflict |
| `413` | `payload_too_large` | `false` | Exceeds upload/request size cap |
| `415` | `unsupported_media_type` | `false` | |
| `422` | `validation_error` | `false` | Schema or content rule violation |
| `429` (rate limit / concurrency limit) | `rate_limited` / `concurrency_limit` | `true` | Wait `retry_after` seconds and retry |
| `429` (monthly quota / static item limit) | `quota_exceeded` / `limit_exceeded` | `false` | Do not retry in a tight loop |
| `503` (feature off / disabled) | `feature_disabled` | `false` | Agent/animation/secret feature off |
| `503` (busy / storage / DB unavailable) | `service_unavailable` | `true` | Transient server pressure |
| `500` / `502` / `504` / other `5xx` | `internal_error` / `bad_gateway` / `gateway_timeout` / `server_error` | `true` | Safe to retry with idempotency key |

If the API returns an explicit structured `code` field, `error.code` preserves that exact server code.

## REST-to-MCP Coverage Table

The server registers **546 tools** (expanded from the original 46). Every REST route family in `src/video_studio/api.py` and `src/video_studio/*_api.py` is mapped below.

### Videos, Jobs, Scripts, Batches & Experiments

| REST Route | MCP Tool | Status |
|---|---|---|
| `POST /v1/jobs` (topic / script / voiceover) | `create_job` | Covered (enhanced with voiceover & caption options) |
| `POST /v1/jobs` (multimodal source: URL / PDF / social post / audio) | `create_source_job` | Covered |
| `POST /v1/jobs` (upload captioning) | `create_caption_job` | Covered |
| `GET /v1/jobs` | `list_jobs` | Covered (enhanced with `before` cursor) |
| `GET /v1/jobs/{job_id}` | `job_status`, `wait_for_job` | Covered |
| `POST /v1/jobs/{job_id}/cancel` | `cancel_job` | Covered |
| `POST /v1/jobs/{job_id}/purge` | `purge_job` | Covered |
| `GET /v1/jobs/{job_id}/files` | `job_files`, `download_job_files` | Covered |
| `POST /v1/jobs/{job_id}/edits` | `edit_job_captions` | Covered |
| `GET /v1/jobs/{job_id}/scenes` | `list_job_scenes` | Covered |
| `POST /v1/jobs/{job_id}/scenes` | `edit_job_scenes` | Covered |
| `GET /v1/jobs/{job_id}/versions` | `list_job_versions` | Covered |
| `POST /v1/jobs/{job_id}/translations` | `translate_job_captions` | Covered |
| `POST /v1/jobs/{job_id}/exports` | `export_job` | Covered (presets, 1080p/1440p/2160p resolution, 30/60 fps, GIF, green-screen) |
| `GET /v1/exports/capabilities` | `get_export_capabilities` | Covered |
| `POST /v1/scripts` | `write_script` | Covered |
| `POST /v1/batches` | `create_batch` | Covered (supports `preset_id`, `brand_kit_id`, `music`, `transition`, `effects`, captions, custom templates) |
| `GET /v1/batches/{batch_id}` | `get_batch` | Covered |
| `POST /v1/experiments` | `create_experiment` | Covered |
| `GET /v1/experiments/{experiment_id}` | `get_experiment` | Covered |
| `POST /v1/experiments/{experiment_id}/observations` | `record_experiment_observation` | Covered |
| `GET /v1/recommendations` | `get_recommendation` | Covered |
| `POST /v1/clips/suggest` | `suggest_clips` | Covered |
| `POST /v1/clips` | `create_magic_clips` | Covered |
| `GET /v1/clips` | `list_magic_clips` | Covered |
| `GET /v1/clips/{batch_id}` | `get_magic_clips_batch` | Covered |

### Drafts

| REST Route | MCP Tool | Status |
|---|---|---|
| `POST /v1/drafts` | `create_draft` | Covered |
| `GET /v1/drafts` | `list_drafts` | Covered |
| `GET /v1/drafts/{draft_id}` | `get_draft` | Covered |
| `PATCH /v1/drafts/{draft_id}` | `update_draft` | Covered |
| `DELETE /v1/drafts/{draft_id}` | `delete_draft` | Covered |
| `POST /v1/drafts/{draft_id}/render` | `render_draft` | Covered |

### Uploads

| REST Route | MCP Tool | Status |
|---|---|---|
| `POST /v1/uploads` + `PATCH /v1/uploads/{id}` + `POST /v1/uploads/{id}/complete` | `upload_file` | Covered (full resumable chunked flow) |
| `GET /v1/uploads` | `list_uploads` | Covered |
| `GET /v1/uploads/{upload_id}` | `get_upload` | Covered |
| `DELETE /v1/uploads/{upload_id}` | `delete_upload` | Covered |

### Presets & Brand Kits

| REST Route | MCP Tool | Status |
|---|---|---|
| `GET /v1/presets` | `list_presets` | Covered |
| `GET /v1/presets/{preset_id}` | `get_preset` | Covered |
| `POST /v1/presets` | `create_preset` | Covered |
| `PATCH /v1/presets/{preset_id}` | `update_preset` | Covered |
| `DELETE /v1/presets/{preset_id}` | `delete_preset` | Covered |

### Studio (Projects, Transcripts, Word Edits, Compositions, Workflow & Render)

| REST Route | MCP Tool | Status |
|---|---|---|
| `POST /v1/studio/media` | `upload_media` | Covered |
| `POST /v1/studio/media/import` | `import_media_from_url` | Covered |
| `POST /v1/studio/projects` | `create_project` | Covered |
| `GET /v1/studio/projects` | `list_projects` | Covered |
| `GET /v1/studio/folders` | `list_folders` | Covered |
| `GET /v1/studio/projects/{project_id}` | `get_project` | Covered |
| `PATCH /v1/studio/projects/{project_id}` | `update_project` | Covered |
| `DELETE /v1/studio/projects/{project_id}` | `delete_project` | Covered |
| `GET /v1/studio/projects/{project_id}/sources/{asset_id}` | `get_project_source` | Covered |
| `GET /v1/studio/projects/{project_id}/markers` | `get_project_markers` | Covered |
| `PUT /v1/studio/projects/{project_id}/markers` | `set_project_markers` | Covered |
| `POST /v1/studio/projects/{project_id}/compositions` | `compose_project_sources` | Covered |
| `POST /v1/studio/projects/{project_id}/compositions/{composition_id}/render` | `render_named_composition` | Covered |
| `POST /v1/studio/projects/{project_id}/transcribe` | `transcribe` | Covered (enhanced with `reference_text`, `idempotency_key`) |
| `GET /v1/studio/projects/{project_id}/transcript` | `get_transcript` | Covered |
| `POST /v1/studio/projects/{project_id}/edits` | `edit_transcript` | Covered |
| `GET /v1/studio/projects/{project_id}/edits` | `list_edits` | Covered |
| `POST /v1/studio/projects/{project_id}/edits/undo` | `undo_edit` | Covered |
| `POST /v1/studio/projects/{project_id}/instructions` | `edit_with_instruction` | Covered |
| `POST /v1/studio/projects/{project_id}/render` | `render` | Covered (enhanced with `soundtrack`, `broll`, workflow look, `idempotency_key`) |
| `POST /v1/studio/projects/{project_id}/clips` | `make_clips` | Covered (enhanced with `idempotency_key`) |
| `POST /v1/studio/projects/{project_id}/cleanup` | `clean_audio` | Covered |
| `POST /v1/studio/projects/{project_id}/revoice` | `revoice_phrase` | Covered |
| `GET /v1/studio/projects/{project_id}/timeline` | `export_timeline` | Covered |
| `POST /v1/studio/animations` | `make_animated_video` | Covered |
| `GET /v1/studio/audio-effects` | `list_studio_audio_effects` | Covered |
| `PUT /v1/studio/projects/{project_id}/editing-workflow` | `start_editing_workflow` | Covered |
| `GET /v1/studio/projects/{project_id}/editing-workflow` | `get_editing_workflow` | Covered |
| `POST /v1/studio/projects/{project_id}/editing-workflow/stages` | `submit_editing_workflow_stage` | Covered |
| `POST /v1/studio/projects/{project_id}/editing-workflow/stages/{stage}/approve` | `approve_editing_workflow_stage` | Covered |
| `GET /v1/studio/usage` | `get_studio_usage` | Covered |
| `GET /v1/studio/capabilities` | `get_studio_capabilities` | Covered |

### Creative Library, Renders & Batches

| REST Route | MCP Tool | Status |
|---|---|---|
| `GET /v1/creative/elements` | `list_creative_elements` | Covered |
| `GET /v1/creative/elements/{library_id}/{design_id}/{revision}` | `get_creative_element` | Covered |
| `POST /v1/creative/elements` | `save_creative_element` | Covered |
| `POST /v1/creative/elements/{library_id}/{design_id}/{revision}/resolve` | `resolve_creative_element` | Covered |
| `POST /v1/creative/renders/estimate` | `estimate_creative_render` | Covered |
| `POST /v1/creative/renders` | `submit_creative_render` | Covered |
| `POST /v1/creative/batches` | `submit_creative_batch` | Covered |
| `GET /v1/creative/batches` | `list_creative_batches` | Covered |
| `GET /v1/creative/batches/{batch_id}` | `get_creative_batch` | Covered |
| `POST /v1/creative/batches/{batch_id}/cancel` | `cancel_creative_batch` | Covered |

### Declarative RenderSpec Renders & Templates

| REST Route | MCP Tool | Status |
|---|---|---|
| `POST /v1/renders/validate` | `validate_render_spec` | Covered |
| `POST /v1/renders/estimate` | `estimate_render_spec` | Covered |
| `POST /v1/renders` | `create_render` | Covered |
| `GET /v1/renders/{render_id}` | `get_render` | Covered |
| `GET /v1/render-templates` | `list_render_templates` | Covered |
| `POST /v1/render-templates` | `create_render_template` | Covered |
| `GET /v1/render-templates/{template_id}` | `get_render_template` | Covered |
| `PATCH /v1/render-templates/{template_id}` | `update_render_template` | Covered |
| `DELETE /v1/render-templates/{template_id}` | `delete_render_template` | Covered |
| `POST /v1/render-templates/{template_id}/preview` | `preview_render_template` | Covered |
| `POST /v1/render-templates/{template_id}/render` | `render_from_template` | Covered |
| `POST /v1/render-templates/{template_id}/batch` | `batch_render_from_template` | Covered |

### Ingest Transforms, Serve Asset Registry & Tenant Destinations

| REST Route | MCP Tool | Status |
|---|---|---|
| `POST /v1/ingest/transforms` | `create_ingest_transform` | Covered |
| `GET /v1/serve/assets` | `list_serve_assets` | Covered |
| `GET /v1/serve/assets/{asset_id}` | `get_serve_asset` | Covered |
| `GET /v1/serve/renders/{render_id}` | `get_serve_render_assets` | Covered |
| `DELETE /v1/serve/assets/{asset_id}` | `delete_serve_asset` | Covered |
| `GET /v1/destinations` | `list_destinations` | Covered |
| `POST /v1/destinations` | `create_destination` | Covered |
| `GET /v1/destinations/{destination_id}` | `get_destination` | Covered |
| `DELETE /v1/destinations/{destination_id}` | `delete_destination` | Covered |
| `GET /v1/destinations/{destination_id}/deliveries` | `list_destination_deliveries` | Covered |
| `POST /v1/destinations/deliveries/{delivery_id}/retry` | `retry_destination_delivery` | Covered |

### Agent Conversations, Runs, Memory, Costs & Schedules

| REST Route | MCP Tool | Status |
|---|---|---|
| `GET /v1/agent/status` | `agent_status` | Covered |
| `POST /v1/agent/conversations` | `create_agent_conversation` | Covered |
| `GET /v1/agent/conversations` | `list_agent_conversations` | Covered |
| `GET /v1/agent/conversations/{conversation_id}` | `get_agent_conversation` | Covered |
| `POST /v1/agent/conversations/{conversation_id}/messages` | `send_agent_message` | Covered |
| `GET /v1/agent/conversations/{conversation_id}/events` | `list_agent_events` | Covered |
| `GET /v1/agent/conversations/{conversation_id}/runs` | `list_agent_runs` | Covered |
| `POST /v1/agent/conversations/{conversation_id}/runs/{run_id}/interrupt` | `interrupt_agent_run` | Covered |
| `POST /v1/agent/conversations/{conversation_id}/runs/{run_id}/steer` | `steer_agent_run` | Covered |
| `POST /v1/agent/conversations/{conversation_id}/runs/{run_id}/answer` | `answer_agent_run` | Covered |
| `GET /v1/agent/conversations/{conversation_id}/actions` | `list_agent_actions` | Covered |
| `GET /v1/agent/conversations/{conversation_id}/trace` | `get_agent_trace` | Covered |
| `GET /v1/agent/conversations/{conversation_id}/outcomes` | `list_agent_outcomes` | Covered |
| `POST /v1/agent/conversations/{conversation_id}/outcomes/{outcome_id}/cancel` | `cancel_agent_outcome` | Covered |
| `GET /v1/agent/tools` | `list_agent_tools` | Covered |
| `PUT /v1/agent/conversations/{conversation_id}/grants` | `set_agent_grants` | Covered |
| `PUT /v1/agent/conversations/{conversation_id}/tool-modes` | `set_agent_tool_modes` | Covered |
| `GET /v1/agent/costs` | `get_agent_costs` | Covered |
| `GET /v1/agent/memory` | `list_agent_memory` | Covered |
| `POST /v1/agent/memory` | `add_agent_memory` | Covered |
| `DELETE /v1/agent/memory/{note_id}` | `delete_agent_memory` | Covered |
| `POST /v1/agent/schedules` | `create_agent_schedule` | Covered |
| `GET /v1/agent/schedules` | `list_agent_schedules` | Covered |
| `GET /v1/agent/schedules/{schedule_id}` | `get_agent_schedule` | Covered |
| `POST /v1/agent/schedules/{schedule_id}/pause` | `pause_agent_schedule` | Covered |
| `POST /v1/agent/schedules/{schedule_id}/resume` | `resume_agent_schedule` | Covered |
| `POST /v1/agent/schedules/{schedule_id}/cancel` | `cancel_agent_schedule` | Covered |
| `GET /v1/agent/schedules/{schedule_id}/occurrences` | `list_agent_schedule_occurrences` | Covered |
| `GET /v1/agent/alerts` | `list_agent_alerts` | Covered |
| `POST /v1/agent/alerts/{alert_id}/read` | `mark_agent_alert_read` | Covered |

### Catalog, Options, Assets, Fonts, Account, Webhooks, Channels & Publishing

| REST Route | MCP Tool | Status |
|---|---|---|
| `GET /v1/account` | `get_account` | Covered |
| `GET /v1/analytics` | `get_analytics` | Covered |
| `GET /v1/analytics/posts` | `get_post_analytics` | Covered |
| `GET /v1/analytics/posts/{publication_id}` | `get_publication_analytics` | Covered |
| `POST /v1/analytics/posts/sync` | `sync_post_analytics` | Covered |
| `GET /v1/analytics/youtube` | `list_youtube_analytics` | Covered |
| `GET /v1/analytics/youtube/summary` | `get_youtube_analytics_summary` | Covered |
| `GET /v1/analytics/youtube/definitions` | `get_youtube_analytics_definitions` | Covered |
| `GET /v1/analytics/youtube/jobs/{job_id}` | `get_youtube_job_analytics` | Covered |
| `GET /v1/analytics/youtube/records/{record_id}` | `get_youtube_analytics_record` | Covered |
| `POST /v1/analytics/youtube/ingest` | `ingest_youtube_analytics` | Covered |
| `GET /v1/analytics/retention/definitions` | `get_retention_timeline_definitions` | Covered |
| `GET /v1/analytics/retention/format-specs` | `list_retention_format_specs` | Covered |
| `PUT /v1/analytics/retention/format-specs/{format_key}` | `upsert_retention_format_spec` | Covered |
| `GET /v1/analytics/retention/format-specs/{format_key}` | `get_retention_format_spec` | Covered |
| `DELETE /v1/analytics/retention/format-specs/{format_key}` | `delete_retention_format_spec` | Covered |
| `POST /v1/analytics/retention/timeline/map` | `map_retention_timeline` | Covered |
| `GET /v1/analytics/retention/timeline` | `list_retention_timeline_snapshots` | Covered |
| `GET /v1/analytics/retention/timeline/jobs/{job_id}` | `get_job_retention_timeline` | Covered |
| `GET /v1/analytics/retention/timeline/{snapshot_id}` | `get_retention_timeline_snapshot` | Covered |
| `DELETE /v1/analytics/retention/timeline/{snapshot_id}` | `delete_retention_timeline_snapshot` | Covered |
| `GET /v1/experiments/{experiment_id}/publications` | `list_experiment_publications` | Covered |
| `POST /v1/experiments/{experiment_id}/publications` | `bind_experiment_publication` | Covered |
| `POST /v1/experiments/{experiment_id}/sync-analytics` | `sync_experiment_analytics` | Covered |
| `POST /v1/jobs/{job_id}/preset` | `save_preset_from_job` | Covered |
| `GET /v1/templates` | `list_templates` | Covered (built-ins + tenant custom templates with preview metadata) |
| `POST /v1/templates` | `create_custom_template` | Covered |
| `GET /v1/templates/{template_id}` | `get_template` | Covered |
| `PATCH /v1/templates/{template_id}` | `update_custom_template` | Covered |
| `DELETE /v1/templates/{template_id}` | `delete_custom_template` | Covered |
| `GET /v1/templates/{template_id}/preview.png` | `download_template_preview` | Covered |
| `GET /v1/voices` | `list_voices` | Covered |
| `GET /v1/visuals` | `list_visuals` | Covered |
| `GET /v1/visual-styles` | `list_visual_styles` | Covered |
| `GET /v1/visual-styles/{style_id}` | `get_visual_style` | Covered |
| `POST /v1/visual-styles` | `create_visual_style` | Covered |
| `PATCH /v1/visual-styles/{style_id}` | `update_visual_style` | Covered |
| `DELETE /v1/visual-styles/{style_id}` | `delete_visual_style` | Covered |
| `GET /v1/transitions` | `list_transitions` | Covered |
| `GET /v1/caption-styles` | `list_caption_styles` | Covered |
| `GET /v1/caption-fonts` | `list_caption_fonts` | Covered |
| `GET /v1/caption-fonts/{font_id}` | `get_caption_font` | Covered |
| `POST /v1/caption-fonts` | `upload_caption_font` | Covered |
| `DELETE /v1/caption-fonts/{font_id}` | `delete_caption_font` | Covered |
| `GET /v1/catalog/models` | `list_catalog_models` | Covered |
| `GET /v1/catalog/types` | `list_catalog_types` | Covered |
| `GET /v1/catalog/types/{id}` | `get_catalog_type` | Covered |
| `POST /v1/catalog/types/{id}/make-like` | `make_like_style` | Covered |
| `GET /v1/assets` | `list_assets` | Covered |
| `POST /v1/assets` | `upload_asset` | Covered |
| `DELETE /v1/assets/{name}` | `delete_asset` | Covered |
| `GET /v1/webhooks/secret` | `get_webhook_secret_state` | Covered |
| `GET /v1/jobs/{job_id}/webhook` | `get_job_webhook` | Covered |
| `GET /v1/channels` | `list_channels` | Covered |
| `GET /v1/channels/{profile_id}` | `get_channel` | Covered |
| `POST /v1/channels` | `create_channel` | Covered |
| `PATCH /v1/channels/{profile_id}` | `update_channel` | Covered |
| `GET /v1/channels/{profile_id}/versions/{version}` | `get_channel_version` | Covered |
| `GET /v1/publications` | `list_publications` | Covered |
| `GET /v1/publications/{pub_id}` | `get_publication` | Covered |
| `POST /v1/publications` | `create_publication` | Covered |
| `PATCH /v1/publications/{pub_id}` | `update_publication` | Covered |
| `POST /v1/publications/{pub_id}/{submit,approve,cancel,reconcile,resolve}` | `publication_action` | Covered |
| `GET /v1/jobs/{job_id}/scorecard` | `get_scorecard` | Covered |
| `POST /v1/jobs/{job_id}/scorecard` | `run_scorecard` | Covered |
| `POST /v1/jobs/{job_id}/scorecard/verdict` | `set_scorecard_verdict` | Covered |
| `GET /v1/channels/{profile_id}/platforms` | `list_social_accounts` | Covered (read-only; connect and disconnect stay on the CLI) |
| `GET /v1/channels/{profile_id}/platforms/{platform}` | `get_social_account` | Covered (read-only; TikTok, Instagram, X, LinkedIn; never returns a token) |
| `GET /v1/publications?platform=` and `POST /v1/publications/{pub_id}` (TikTok, Instagram Reels, X, LinkedIn) | `create_social_post`, `list_social_posts`, `get_social_post`, `submit_social_post`, `approve_social_post`, `cancel_social_post`, `schedule_social_post` | Covered |
| `GET /v1/commissioning/commissions` | `list_commissions` | Covered |
| `GET /v1/commissioning/commissions/{commission_id}` | `get_commission` | Covered |
| `GET /v1/tools` | `tools_list` | Covered |
| `POST /v1/tools/{name}/runs` | `tools_run` | Covered |

### 3D Modeling & Camera Shots (Sculta + Three.js)

| REST Route | MCP Tool | Status |
|---|---|---|
| `GET /v1/model3d/status` | `model3d_status` | Covered |
| `POST /v1/model3d/eval` | `model3d_eval` | Covered |
| `POST /v1/model3d/shot` | `model3d_shot` | Covered |

### Style Bibles & Film Director Workflow

| REST Route | MCP Tool | Status |
|---|---|---|
| `GET /v1/style-bibles` | `list_style_bibles` | Covered |
| `GET /v1/style-bibles/{bible_ref}` / `GET /v1/style-bibles/active` | `get_style_bible` | Covered |
| `POST /v1/style-bibles` | `create_style_bible` | Covered |
| `PATCH /v1/style-bibles/{bible_ref}` | `edit_style_bible` | Covered |
| `POST /v1/style-bibles/{bible_ref}/use` | `use_style_bible` | Covered |
| `GET /v1/films/styles` | `list_film_styles` | Covered |
| `POST /v1/films/style-test` | `run_film_style_test` | Covered |
| `POST /v1/films/ideas` | `generate_film_ideas` | Covered |
| `POST /v1/films/plan` | `plan_film` | Covered |
| `GET /v1/films/{film_id}` | `get_film` | Covered |
| `POST /v1/films/{film_id}/approve` | `approve_film` | Covered |
| `POST /v1/films/{film_id}/revise` | `revise_film` | Covered |
| `POST /v1/films/{film_id}/render` | `render_film` | Covered |
| `POST /v1/films/{film_id}/fix` | `fix_film` | Covered |
| `POST /v1/films/{film_id}/export` | `export_film` | Covered |
| `POST /v1/films/{film_id}/thumbnails` | `generate_film_thumbnails` | Covered |
| `POST /v1/films/{film_id}/titles` | `generate_film_titles` | Covered |
| `POST /v1/films/shots/preview` | `preview_shot_frame` | Covered |
| `POST /v1/films/shots/{gate_id}/approve` | `approve_shot_frame` | Covered |
| `POST /v1/films/shots/{gate_id}/render` | `render_shot_from_gate` | Covered |

### Localization, Subtitles, Glossaries & Dubbing

| REST Route | MCP Tool | Status |
|---|---|---|
| `GET /v1/localize/languages` | `list_localize_languages` | Covered |
| `POST /v1/jobs/{job_id}/translations` | `translate_job_localized` | Covered |
| `POST /v1/jobs/{job_id}/dub` | `dub_job` | Covered |
| `POST /v1/subtitles/validate` / `POST /v1/jobs/{job_id}/subtitles/validate` | `validate_subtitles` | Covered |
| `GET /v1/jobs/{job_id}/subtitles` | `export_subtitles` | Covered |
| `POST /v1/jobs/{job_id}/subtitles/optimize` | `optimize_subtitles` | Covered |
| `GET /v1/glossaries` | `get_glossary` | Covered |
| `POST /v1/glossaries/terms` | `upsert_glossary_terms` | Covered |
| `DELETE /v1/glossaries/terms/{src}` | `delete_glossary_term` | Covered |

### Audio Polish

| REST Route | MCP Tool | Status |
|---|---|---|
| `GET /v1/audio-polish/capabilities` | `audio_polish_capabilities` | Covered |
| `POST /v1/audio-polish/measure` | `audio_polish_measure` | Covered |
| `POST /v1/audio-polish/normalize` | `audio_polish_normalize` | Covered |
| `POST /v1/audio-polish/denoise` | `audio_polish_denoise` | Covered |
| `POST /v1/audio-polish/waveform` | `audio_polish_waveform` | Covered |
| `GET /v1/audio-polish/jobs/{job_id}/verify` | `audio_polish_verify` | Covered |

### Tenant Media Library

| REST Route | MCP Tool | Status |
|---|---|---|
| `GET /v1/media` | `list_library_media` | Covered |
| `POST /v1/media` | `upload_library_media` | Covered |
| `GET /v1/media/items/{media_id}` | `get_library_media` | Covered |
| `GET /v1/media/items/{media_id}/content` | `download_library_media` | Covered |
| `DELETE /v1/media/items/{media_id}` | `delete_library_media` | Covered |
| `POST /v1/jobs` (library media refs) | `create_job_with_library_media` | Covered |

### Auto-Reframe (Face Tracking)

| REST Route | MCP Tool | Status |
|---|---|---|
| `GET /v1/reframe/status` | `reframe_status` | Covered |
| `POST /v1/reframe` | `create_reframe` | Covered |
| `GET /v1/reframe` | `list_reframes` | Covered |
| `GET /v1/reframe/{job_id}` | `get_reframe` | Covered |
| `GET /v1/reframe/{job_id}/verify` | `get_reframe_verify` | Covered |

### Transcript Cuts & Configurable Filler Removal

| REST Route | MCP Tool | Status |
|---|---|---|
| `GET /v1/transcript-cuts/fillers` | `list_filler_words` | Covered |
| `GET /v1/jobs/{job_id}/transcript` | `get_job_transcript` | Covered |
| `POST /v1/jobs/{job_id}/transcript/cuts/preview` | `preview_transcript_cuts` | Covered |
| `POST /v1/jobs/{job_id}/transcript/cuts` | `create_transcript_cut_job` | Covered |

### Brand Kits (Logo Watermark, Caption Colors/Font, Intro/Outro)

| REST Route | MCP Tool | Status |
|---|---|---|
| `GET /v1/brand-kits` | `list_brand_kits` | Covered |
| `GET /v1/brand-kits/default` | `get_default_brand_kit` | Covered |
| `GET /v1/brand-kits/{kit_id}` | `get_brand_kit` | Covered |
| `POST /v1/brand-kits` | `create_brand_kit` | Covered |
| `PATCH /v1/brand-kits/{kit_id}` | `update_brand_kit` | Covered |
| `DELETE /v1/brand-kits/{kit_id}` | `delete_brand_kit` | Covered |
| `PUT /v1/brand-kits/{kit_id}/logo` | `upload_brand_kit_logo` | Covered |
| `PUT /v1/brand-kits/{kit_id}/font` | `upload_brand_kit_font` | Covered |
| `PUT /v1/brand-kits/{kit_id}/intro` | `upload_brand_kit_intro` | Covered |
| `PUT /v1/brand-kits/{kit_id}/outro` | `upload_brand_kit_outro` | Covered |
### Auto B-roll Compositor

| REST Route | MCP Tool | Status |
|---|---|---|
| `GET /v1/broll/layouts` | `list_broll_layouts` | Covered |
| `POST /v1/broll/plan` | `plan_broll_inserts` | Covered |
| `POST /v1/broll/jobs` | `create_broll_job` | Covered |
| `GET /v1/broll/jobs/{job_id}/manifest` | `get_broll_manifest` | Covered |

### Team Workspaces, Invites, Server-Side Sessions & OIDC SSO

| REST Route | MCP Tool | Status |
|---|---|---|
| `GET /v1/team/workspace` | `get_team_workspace` | Covered |
| `GET /v1/team/members` | `list_team_members` | Covered |
| `GET /v1/team/members/{user_id}` | `get_team_member` | Covered |
| `PATCH /v1/team/members/{user_id}` | `update_team_member_role` | Covered |
| `DELETE /v1/team/members/{user_id}` | `remove_team_member` | Covered |
| `GET /v1/team/invites` | `list_team_invites` | Covered |
| `GET /v1/team/invites/{invite_id}` | `get_team_invite` | Covered |
| `DELETE /v1/team/invites/{invite_id}` | `revoke_team_invite` | Covered |
| `GET /v1/auth/sessions` | `list_auth_sessions` | Covered |
| `DELETE /v1/auth/sessions/{session_id}` | `revoke_auth_session` | Covered |
| `GET /v1/team/sso/oidc` | `get_team_oidc_config` | Covered |

### Demo Capture

| REST Route | MCP Tool | Status |
|---|---|---|
| `POST /v1/demo-captures/fixture` | `demo_capture_fixture` | Covered |
| `POST /v1/demo-captures/script` | `demo_capture_script` | Covered |
| `POST /v1/demo-captures/runs` | `demo_capture_run` | Covered |
| `GET /v1/demo-captures/runs` | `list_demo_capture_runs` | Covered |
| `GET /v1/demo-captures/runs/{run_id}` | `get_demo_capture_run` | Covered |
| `GET /v1/demo-captures/runs/{run_id}/timeline` | `get_demo_capture_timeline` | Covered |
| `GET /v1/demo-captures/runs/{run_id}/verify` | `get_demo_capture_verify` | Covered |

### General Research Sources & Originality

| REST Route | MCP Tool | Status |
|---|---|---|
| `POST /v1/research/sources/fetch` | `fetch_research_sources` | Covered |
| `GET /v1/research/sources` | `list_research_sources` | Covered |
| `GET /v1/research/sources/{source_ref}` | `get_research_source` | Covered |
| `DELETE /v1/research/sources/{source_ref}` | `delete_research_source` | Covered |
| `POST /v1/research/claims/verify` | `verify_research_claims` | Covered |
| `POST /v1/research/originality/check` | `check_research_originality` | Covered |
| `POST /v1/researched-scripts/generate` | `generate_researched_script` | Covered |
| `POST /v1/researched-scripts/rubric` | `evaluate_researched_script_rubric` | Covered |
| `GET /v1/researched-scripts` | `list_researched_scripts` | Covered |
| `GET /v1/researched-scripts/{run_id}` | `get_researched_script` | Covered |
| `DELETE /v1/researched-scripts/{run_id}` | `delete_researched_script` | Covered |
| `POST /v1/researched-scripts/{run_id}/render` | `render_researched_script` | Covered |

### Multi-Speaker Dialogues & AI News Scripts

| REST Route | MCP Tool | Status |
|---|---|---|
| `GET /v1/dialogues/voices` | `list_dialogue_voices` | Covered |
| `POST /v1/dialogues` | `create_dialogue` | Covered |
| `GET /v1/dialogues` | `list_dialogues` | Covered |
| `GET /v1/dialogues/{dialogue_id}` | `get_dialogue` | Covered |
| `PATCH /v1/dialogues/{dialogue_id}` | `update_dialogue` | Covered |
| `DELETE /v1/dialogues/{dialogue_id}` | `delete_dialogue` | Covered |
| `POST /v1/dialogues/{dialogue_id}/render` | `render_dialogue` | Covered |

### Motion-Graphics Scenes

| REST Route | MCP Tool | Status |
|---|---|---|
| `GET /v1/motion-graphics/templates` | `list_motion_graphics_templates` | Covered |
| `GET /v1/motion-graphics/templates/{template_id}` | `get_motion_graphics_template` | Covered |
| `POST /v1/motion-graphics/validate` | `validate_motion_graphics_spec` | Covered |
| `POST /v1/motion-graphics/scenes` | `create_motion_graphics_scene` | Covered |
| `GET /v1/motion-graphics/scenes` | `list_motion_graphics_scenes` | Covered |
| `GET /v1/motion-graphics/scenes/{scene_id}` | `get_motion_graphics_scene` | Covered |
| `PATCH /v1/motion-graphics/scenes/{scene_id}` | `update_motion_graphics_scene` | Covered |
| `DELETE /v1/motion-graphics/scenes/{scene_id}` | `delete_motion_graphics_scene` | Covered |
| `POST /v1/motion-graphics/scenes/{scene_id}/preview` | `preview_motion_graphics_scene` | Covered |
| `POST /v1/motion-graphics/scenes/{scene_id}/render` | `render_motion_graphics_scene` | Covered |

### Example Gallery & Remixable Sample Projects

| REST Route | MCP Tool | Status |
|---|---|---|
| `GET /v1/gallery/samples` | `list_gallery_samples` | Covered |
| `GET /v1/gallery/samples/{sample_id}` | `get_gallery_sample` | Covered |
| `POST /v1/gallery/samples/{sample_id}/prefill` | `prefill_gallery_sample` | Covered |
| `POST /v1/gallery/remixes` | `create_gallery_remix` | Covered |
| `GET /v1/gallery/remixes` | `list_gallery_remixes` | Covered |
| `GET /v1/gallery/remixes/{remix_id}` | `get_gallery_remix` | Covered |
| `PATCH /v1/gallery/remixes/{remix_id}` | `update_gallery_remix` | Covered |
| `DELETE /v1/gallery/remixes/{remix_id}` | `delete_gallery_remix` | Covered |
| `POST /v1/gallery/remixes/{remix_id}/render` | `render_gallery_remix` | Covered |
| `GET /v1/gallery/remixes/{remix_id}/verify` | `get_gallery_remix_verify` | Covered |

### Automation Integrations (Zapier, Make, n8n)

| REST Route | MCP Tool | Status |
|---|---|---|
| `GET /v1/integrations/connectors` | `list_integration_connectors` | Covered |
| `GET /v1/integrations/connectors/{connector}` | `get_integration_connector` | Covered |
| `POST /v1/integrations/connectors/validate` | `validate_integration_connectors` | Covered |
| `GET /v1/webhooks/subscriptions` | `list_webhook_subscriptions` | Covered |
| `GET /v1/webhooks/subscriptions/{subscription_id}` | `get_webhook_subscription` | Covered |
| `POST /v1/webhooks/subscriptions` | `create_webhook_subscription` | Covered |
| `DELETE /v1/webhooks/subscriptions/{subscription_id}` | `delete_webhook_subscription` | Covered |
| `GET /v1/webhooks/subscriptions/{subscription_id}/deliveries` | `list_webhook_subscription_deliveries` | Covered |
| `POST /v1/webhooks/subscriptions/{subscription_id}/test` | `test_webhook_subscription` | Covered |

### Trend & Idea Research (Intel)

| REST Route | MCP Tool | Status |
|---|---|---|
| `POST /v1/intel/trends` | `research_trends` | Covered |
| `GET /v1/intel/trends` | `list_trend_reports` | Covered |
| `GET /v1/intel/trends/{report_id}` | `get_trend_report` | Covered |
| `DELETE /v1/intel/trends/{report_id}` | `delete_trend_report` | Covered |
| `POST /v1/intel/outliers` | `discover_outliers` | Covered |
| `GET /v1/intel/outliers` | `list_outlier_reports` | Covered |
| `GET /v1/intel/outliers/{report_id}` | `get_outlier_report` | Covered |
| `DELETE /v1/intel/outliers/{report_id}` | `delete_outlier_report` | Covered |
| `GET /v1/intel/reference` | `inspect_reference_video` | Covered |
| `GET /v1/intel/quota` | `get_research_quota` | Covered |
| `POST /v1/intel/reference-profiles` | `profile_reference` | Covered |
| `GET /v1/intel/reference-profiles` | `list_reference_profiles` | Covered |
| `GET /v1/intel/reference-profiles/{profile_id}` | `get_reference_profile` | Covered |
| `DELETE /v1/intel/reference-profiles/{profile_id}` | `delete_reference_profile` | Covered |
| `POST /v1/intel/format-profiles` | `analyze_reference_format` | Covered |
| `GET /v1/intel/format-profiles` | `list_format_profiles` | Covered |
| `GET /v1/intel/format-profiles/{profile_id}` | `get_format_profile` | Covered |
| `POST /v1/intel/topic-demand` | `measure_topic_demand` | Covered |
| `POST /v1/intel/niche` | `research_niche` | Covered |

### Free Public Tools & Workspace Promotion

| REST Route | MCP Tool | Status |
|---|---|---|
| `GET /v1/public-tools` | `list_public_tools` | Covered |
| `POST /v1/public-tools/script` | `generate_public_script` | Covered |
| `POST /v1/public-tools/hooks` | `generate_public_hooks` | Covered |
| `POST /v1/public-tools/safe-zone/check` | `check_public_safe_zones` | Covered |
| `POST /v1/public-tools/subtitles/convert` | `convert_public_subtitles` | Covered |
| `POST /v1/public-tools/artifacts` | `save_public_tool_artifact` | Covered |
| `GET /v1/public-tools/artifacts` | `list_public_tool_artifacts` | Covered |
| `GET /v1/public-tools/artifacts/{artifact_id}` | `get_public_tool_artifact` | Covered |
| `DELETE /v1/public-tools/artifacts/{artifact_id}` | `delete_public_tool_artifact` | Covered |

### Music Videos (Beat & Lyric Sync)

| REST Route | MCP Tool | Status |
|---|---|---|
| `GET /v1/music-videos/capabilities` | `music_video_capabilities` | Covered |
| `GET /v1/music-videos` | `list_music_videos` | Covered |
| `POST /v1/music-videos` | `create_music_video` | Covered |
| `GET /v1/music-videos/{music_video_id}` | `get_music_video` | Covered |
| `PATCH /v1/music-videos/{music_video_id}` | `update_music_video` | Covered |
| `DELETE /v1/music-videos/{music_video_id}` | `delete_music_video` | Covered |
| `POST /v1/music-videos/{music_video_id}/analyze` | `analyze_music_video` | Covered |
| `POST /v1/music-videos/{music_video_id}/sync-lyrics` | `sync_music_video_lyrics` | Covered |
| `GET /v1/music-videos/{music_video_id}/beats` | `get_music_video_beats` | Covered |
| `GET /v1/music-videos/{music_video_id}/lyrics` | `get_music_video_lyrics` | Covered |
| `POST /v1/music-videos/{music_video_id}/render` | `render_music_video` | Covered |

### Google Drive Folder Automation (`drive.file` scope)

| REST Route | MCP Tool | Status |
|---|---|---|
| `GET /v1/gdrive/connections` | `list_gdrive_connections` | Covered (metadata only, no tokens) |
| `GET /v1/gdrive/connections/{connection_id}` | `get_gdrive_connection` | Covered (metadata only, no tokens) |
| `GET /v1/gdrive/watches` | `list_gdrive_watches` | Covered |
| `GET /v1/gdrive/watches/{watch_id}` | `get_gdrive_watch` | Covered |
| `POST /v1/gdrive/watches` | `create_gdrive_watch` | Covered |
| `PATCH /v1/gdrive/watches/{watch_id}` | `update_gdrive_watch` | Covered |
| `DELETE /v1/gdrive/watches/{watch_id}` | `delete_gdrive_watch` | Covered |
| `POST /v1/gdrive/watches/{watch_id}/sync` | `sync_gdrive_watch` | Covered |
| `GET /v1/gdrive/items` | `list_gdrive_items` | Covered |
| `GET /v1/gdrive/items/{item_id}` | `get_gdrive_item` | Covered |
| `POST /v1/gdrive/items/{item_id}/writeback` | `writeback_gdrive_item` | Covered (requires `approved=true`) |

### Consistent Characters & Photo-to-Effect Clips

| REST Route | MCP Tool | Status |
|---|---|---|
| `GET /v1/characters/rigs` | `list_character_rigs` | Covered |
| `GET /v1/characters` | `list_characters` | Covered |
| `GET /v1/characters/{character_id}` | `get_character` | Covered |
| `POST /v1/characters` | `create_character` | Covered |
| `PATCH /v1/characters/{character_id}` | `update_character` | Covered |
| `DELETE /v1/characters/{character_id}` | `delete_character` | Covered |
| `PUT /v1/characters/{character_id}/references` | `upload_character_reference` | Covered |
| `POST /v1/characters/{character_id}/train` | `train_character` | Covered |
| `POST /v1/jobs` (`character_id`) | `create_character_job` | Covered |
| `GET /v1/photo-effects/presets` | `list_photo_effect_presets` | Covered |
| `POST /v1/photo-effects` / `POST /v1/photo-effects/upload` | `create_photo_effect` | Covered |
| `GET /v1/photo-effects` | `list_photo_effects` | Covered |
| `GET /v1/photo-effects/{clip_id}` | `get_photo_effect` | Covered |
| `DELETE /v1/photo-effects/{clip_id}` | `delete_photo_effect` | Covered |

### Long-Form 16:9 Jobs (Orientation & Plan Limits)

| REST Route | MCP Tool | Status |
|---|---|---|
| `GET /v1/longform/policy` | `get_longform_policy` | Covered |
| `GET /v1/longform/templates` | `list_longform_templates` | Covered |
| `POST /v1/longform/validate` | `validate_longform_job` | Covered |
| `POST /v1/longform/jobs` | `create_longform_job` | Covered |
| `GET /v1/longform/jobs` | `list_longform_jobs` | Covered |
| `GET /v1/longform/jobs/{job_id}` | `get_longform_job` | Covered |
| `POST /v1/longform/jobs/{job_id}/cancel` | `cancel_longform_job` | Covered |
| `GET /v1/longform/jobs/{job_id}/verify` | `get_longform_verify` | Covered |

### Talking AI Avatar Presenters

| REST Route | MCP Tool | Status |
|---|---|---|
| `GET /v1/avatars/stock` | `list_stock_avatars` | Covered |
| `GET /v1/avatars/stock/{avatar_id}` | `get_stock_avatar` | Covered |
| `GET /v1/avatars/providers` | `list_avatar_providers` | Covered |
| `POST /v1/avatars/custom` | `create_custom_avatar` | Covered |
| `GET /v1/avatars/custom` | `list_custom_avatars` | Covered |
| `GET /v1/avatars/custom/{avatar_id}` | `get_custom_avatar` | Covered |
| `DELETE /v1/avatars/custom/{avatar_id}` | `delete_custom_avatar` | Covered |
| `POST /v1/avatars/scenes` | `create_avatar_scene` | Covered |
| `GET /v1/avatars/scenes` | `list_avatar_scenes` | Covered |
| `GET /v1/avatars/scenes/{scene_id}` | `get_avatar_scene` | Covered |
| `PATCH /v1/avatars/scenes/{scene_id}` | `update_avatar_scene` | Covered |
| `DELETE /v1/avatars/scenes/{scene_id}` | `delete_avatar_scene` | Covered |
| `POST /v1/avatars/scenes/{scene_id}/render` | `render_avatar_scene` | Covered |
| `GET /v1/avatars/scenes/{scene_id}/disclosure` | `get_avatar_scene_disclosure` | Covered |

### Voice Studio (Voice Cloning, Voice Design & Voice Changer)

| REST Route | MCP Tool | Status |
|---|---|---|
| `GET /v1/voice-studio/models` | `list_voice_studio_models` | Covered |
| `GET /v1/voice-studio/consent-phrase` | `get_voice_consent_phrase` | Covered |
| `GET /v1/voice-studio/voices` | `list_custom_voices` | Covered |
| `GET /v1/voice-studio/voices/{voice_id}` | `get_custom_voice` | Covered |
| `POST /v1/voice-studio/voices/clone` | `clone_voice` | Covered |
| `POST /v1/voice-studio/voices/design` | `design_voice` | Covered |
| `PATCH /v1/voice-studio/voices/{voice_id}` | `update_custom_voice` | Covered |
| `DELETE /v1/voice-studio/voices/{voice_id}` | `delete_custom_voice` | Covered |
| `POST /v1/voice-studio/voices/{voice_id}/synthesize` | `synthesize_custom_voice` | Covered |
| `POST /v1/voice-studio/change` | `change_voice` | Covered |
| `GET /v1/voice-studio/changes` | `list_voice_changes` | Covered |
| `GET /v1/voice-studio/changes/{run_id}` | `get_voice_change` | Covered |
| `DELETE /v1/voice-studio/changes/{run_id}` | `delete_voice_change` | Covered |

### Custom Avatar of Yourself (Self-Avatars)

| REST Route | MCP Tool | Status |
|---|---|---|
| `GET /v1/self-avatars/consent-template` | `get_self_avatar_consent_template` | Covered |
| `POST /v1/self-avatars` | `create_self_avatar` | Covered |
| `GET /v1/self-avatars` | `list_self_avatars` | Covered |
| `GET /v1/self-avatars/{avatar_id}` | `get_self_avatar` | Covered |
| `PATCH /v1/self-avatars/{avatar_id}` | `update_self_avatar` | Covered |
| `DELETE /v1/self-avatars/{avatar_id}` | `delete_self_avatar` | Covered |
| `GET /v1/self-avatars/{avatar_id}/consent` | `get_self_avatar_consent` | Covered |
| `POST /v1/self-avatars/{avatar_id}/renders` | `render_self_avatar` | Covered |
| `GET /v1/self-avatars/{avatar_id}/renders` | `list_self_avatar_renders` | Covered |
| `GET /v1/self-avatars/{avatar_id}/renders/{render_id}` | `get_self_avatar_render` | Covered |
| `GET /v1/self-avatars/{avatar_id}/renders/{render_id}/provenance` | `get_self_avatar_render_provenance` | Covered |
| `DELETE /v1/self-avatars/{avatar_id}/renders/{render_id}` | `delete_self_avatar_render` | Covered |
| `PUT /v1/intel/format-envelopes/{format_name}` | `upsert_format_envelope` | Covered |
| `GET /v1/intel/format-envelopes` | `list_format_envelopes` | Covered |
| `GET /v1/intel/format-envelopes/{format_name}` | `get_format_envelope` | Covered |
| `DELETE /v1/intel/format-envelopes/{format_name}` | `delete_format_envelope` | Covered |
| `POST /v1/intel/opportunities/rank` | `rank_opportunities` | Covered |
| `GET /v1/intel/opportunities` | `list_opportunity_reports` | Covered |
| `GET /v1/intel/opportunities/{report_id}` | `get_opportunity_report` | Covered |
| `DELETE /v1/intel/opportunities/{report_id}` | `delete_opportunity_report` | Covered |

### AI Music Generation (Commercial-Licensed)

| REST Route | MCP Tool | Status |
|---|---|---|
| `GET /v1/music/models` | `list_music_models` | Covered |
| `POST /v1/music/estimate` | `estimate_music` | Covered |
| `POST /v1/music/tracks` | `generate_music_track` | Covered |
| `GET /v1/music/tracks` | `list_music_tracks` | Covered |
| `GET /v1/music/tracks/{track_id}` | `get_music_track` | Covered |
| `GET /v1/music/tracks/{track_id}/audio` | `download_music_track` | Covered |
| `POST /v1/music/tracks/{track_id}/save-to-library` | `save_music_track_to_library` | Covered |
| `POST /v1/music/tracks/{track_id}/render` | `render_video_with_music_track` | Covered |
| `DELETE /v1/music/tracks/{track_id}` | `delete_music_track` | Covered |

### Owner-Attested YouTube & Social Link Imports

| REST Route | MCP Tool | Status |
|---|---|---|
| `GET /v1/link-imports/platforms` | `list_link_import_platforms` | Covered |
| `POST /v1/link-imports/inspect` | `inspect_link_import` | Covered |
| `POST /v1/link-imports` | `create_link_import` | Covered |
| `GET /v1/link-imports` | `list_link_imports` | Covered |
| `GET /v1/link-imports/{import_id}` | `get_link_import` | Covered |
| `GET /v1/link-imports/{import_id}/provenance` | `get_link_import_provenance` | Covered |
| `POST /v1/link-imports/{import_id}/caption` | `caption_link_import` | Covered |
| `DELETE /v1/link-imports/{import_id}` | `delete_link_import` | Covered |

### Storyboard / Production Timeline

| REST Route | MCP Tool | Status |
|---|---|---|
| `GET /v1/schemas/storyboard/1` | `get_storyboard_schema` | Covered |
| `POST /v1/storyboards` | `create_storyboard` | Covered |
| `POST /v1/storyboards/draft` | `draft_storyboard` | Covered |
| `POST /v1/storyboards/import` | `import_storyboard` | Covered |
| `GET /v1/storyboards` | `list_storyboards` | Covered |
| `GET /v1/storyboards/{storyboard_id}` | `get_storyboard` | Covered |
| `PATCH /v1/storyboards/{storyboard_id}` | `update_storyboard` | Covered |
| `DELETE /v1/storyboards/{storyboard_id}` | `delete_storyboard` | Covered |
| `POST /v1/storyboards/validate`, `POST /v1/storyboards/{storyboard_id}/validate` | `validate_storyboard` | Covered |
| `POST /v1/storyboards/{storyboard_id}/approve` | `approve_storyboard` | Covered |
| `POST /v1/storyboards/{storyboard_id}/compile` | `compile_storyboard` | Covered |
| `POST /v1/storyboards/{storyboard_id}/render` | `render_storyboard` | Covered |
| `GET /v1/storyboards/{storyboard_id}/export` | `export_storyboard` | Covered |

### Internet Clip Sourcing & Fair-Use Guardrails

| REST Route | MCP Tool | Status |
|---|---|---|
| `POST /v1/clips/sources/search` | `clip_sources_search` | Covered |
| `POST /v1/clips/sources/fetch` | `clip_sources_fetch` | Covered |
| `GET /v1/clips/sources` | `clip_sources_list` | Covered |
| `GET /v1/clips/sources/{clip_id}` | `clip_source_get` | Covered |
| `POST /v1/clips/sources/takedown` | `clip_sources_takedown` | Covered |
| `GET /v1/clips/policy` | `clip_policy_get` | Covered |
| `PUT /v1/clips/policy` | `clip_policy_update` | Covered |
| `POST /v1/clips/validate` | `clip_guardrails_validate` | Covered |
| `POST /v1/clips/plans` | `clip_plan_create` | Covered |
| `POST /v1/clips/plans/realtime` | `clip_plan_realtime` | Covered |
| `POST /v1/clips/plans/{plan_id}/approve` | `clip_plan_approve` | Covered |

### Style from URL (Custom Templates from Reference Video URLs)

| REST Route | MCP Tool | Status |
|---|---|---|
| `POST /v1/templates/from-url` | `create_template_from_url` | Covered |
| `GET /v1/templates/from-url` | `list_templates_from_url` | Covered |
| `GET /v1/templates/from-url/{style_job_id}` | `get_template_from_url` | Covered |
| `GET /v1/templates/from-url/{style_job_id}/events` | `get_template_from_url_events` | Covered |
| `GET /v1/templates/from-url/{style_job_id}/report` | `get_template_from_url_report` | Covered |
| `PATCH /v1/templates/from-url/{style_job_id}` | `update_template_from_url` | Covered |
| `POST /v1/templates/from-url/{style_job_id}/save` | `save_template_from_url` | Covered |
| `POST /v1/templates/from-url/{style_job_id}/rerun` | `rerun_template_from_url` | Covered |
| `DELETE /v1/templates/from-url/{style_job_id}` | `delete_template_from_url` | Covered |

### Channel Studio & Owner-Only Colab GPU Compute

| API route | MCP tool | Status |
|---|---|---|
| `POST /v1/channel-studio/wizard/research-niches` | `channel_studio_research_niches` | Covered |
| `POST /v1/channel-studio/wizard/style-frame` | `channel_studio_style_frame` | Covered |
| `POST /v1/channel-studio/wizard/voice-samples` | `channel_studio_voice_samples` | Covered |
| `GET /v1/channel-studio/channels` | `list_channel_studios` | Covered |
| `POST /v1/channel-studio/channels` | `create_channel_studio` | Covered |
| `GET /v1/channel-studio/channels/{channel_id}` | `get_channel_studio` | Covered |
| `POST /v1/channel-studio/channels/{channel_id}/art` | `generate_channel_studio_art` | Covered |
| `POST /v1/channel-studio/channels/{channel_id}/episodes` | `create_channel_studio_episode` | Covered |
| `POST /v1/channel-studio/channels/{channel_id}/batches` | `create_channel_studio_batch` | Covered |
| `GET /v1/channel-studio/episodes` | `list_channel_studio_episodes` | Covered |
| `POST /v1/channel-studio/episodes/{episode_id}/approve` | `approve_channel_studio_episode` | Covered |
| `POST /v1/channel-studio/episodes/{episode_id}/packaging` | `generate_channel_studio_packaging` | Covered |
| `POST /v1/channel-studio/episodes/{episode_id}/packaging/edit-region` | `edit_channel_studio_thumbnail_region` | Covered |
| `GET /v1/colab/status` | `colab_status` | Covered |
| `GET /v1/colab/models` | `list_colab_models` | Covered |
| `POST /v1/colab/jobs/comfyui-image` | `run_colab_comfyui_image` | Covered (owner-only `VS_COLAB_ENABLED`) |
| `GET /v1/colab/usage` | `colab_usage` | Covered |
| `POST /v1/colab/sessions/{session_id}/disconnect` | `colab_disconnect_session` | Covered |

### Agentic Director

| REST Route | MCP Tool | Status |
|---|---|---|
| `POST /v1/director/runs` | `director_run` | Covered |
| `GET /v1/director/runs` | `list_director_runs` | Covered |
| `GET /v1/director/runs/{run_id}` | `director_status` | Covered |
| `GET /v1/director/runs/{run_id}/events` | `director_events` | Covered |
| `GET /v1/director/runs/{run_id}/log` | `director_log` | Covered |
| `POST /v1/director/runs/{run_id}/approve` | `director_approve` | Covered |

### Billing v2 (Read-Only)

| REST Route | MCP Tool | Status |
|---|---|---|
| `GET /v1/billing/plans` | `list_billing_plans` | Covered |
| `GET /v1/billing/status` | `get_billing_status` | Covered |
| `GET /v1/billing/usage` | `get_billing_usage` | Covered |

### Intentionally Excluded Routes

| Route family | Reason excluded from MCP |
|---|---|
| `PUT /v1/intel/youtube-key` | Storing or clearing a tenant YouTube Data API key is credential management: use `video-studio intel youtube-key set --key-file` so API keys never pass through an LLM context or argv. |
| `POST /v1/gdrive/oauth/authorize-url`, `POST/PATCH/DELETE /v1/gdrive/connections*` | OAuth token credential management stays on the CLI (`video-studio gdrive connections create --token-file`) and dashboard so agents never handle raw OAuth tokens. |
| `PUT/DELETE /v1/channels/{id}/platforms/{platform}` | Connecting a TikTok, Instagram, X or LinkedIn token is credential management: use `video-studio social accounts connect --token-file` (the token never goes through an agent or argv). |
| `POST/GET /v1/keys*`, `POST /v1/webhooks/secret`, `PUT/DELETE /v1/channels/{id}/credential`, `GET/PUT/DELETE/POST /v1/integrations/voicebox*`, `POST /v1/team/invites`, `POST /v1/auth/invites/accept`, `POST /v1/auth/sessions*`, `PUT/DELETE /v1/team/sso/oidc`, `POST /v1/auth/oidc/{slug}/*` | Credential, secret, invite-token, session-cookie, and OAuth/OIDC client-secret management stays on the CLI (`video-studio keys`, `video-studio team`, `video-studio webhooks`, `video-studio youtube login`) and dashboard so agents cannot mint, rotate, or exfiltrate secrets or session tokens. |
| `POST /v1/billing/checkout`, `POST /v1/billing/public-checkout`, `POST /v1/billing/topup`, `POST /v1/billing/portal`, `POST /v1/billing/webhook`, `POST /v1/billing/polar/webhook` | Human subscription/top-up checkout and inbound Polar/Stripe webhook surface (read-only inspection is exposed via `list_billing_plans`, `get_billing_status`, and `get_billing_usage`). |
| `GET /v1/media/{token}`, `GET /v1/voices/{id}/preview`, `GET /v1/caption-styles/{id}/preview.png`, `GET /v1/gallery/samples/{id}/poster.png`, `GET /v1/gallery/samples/{id}/video`, `GET /v1/gallery/remixes/{id}/video`, `GET /v1/self-avatars/{avatar_id}/media/{kind}`, `GET /v1/self-avatars/{avatar_id}/renders/{render_id}/artifacts/{filename}`, `GET /v1/studio/.../previews/...`, `PUT /v1/studio/...` signed direct PUT routes | Binary media streaming and signed upload/download URLs (use `download_job_files`, `upload_media`, `upload_file`, `video-studio self-avatars media|download`, or `video-studio gallery poster|video|remix download` instead). |
| `/v1/descript/*`, `/v1/studio/drive-media/*`, `/v1/studio/project-folders/*`, `/v1/studio/published/*`, `/v1/studio/shared/*` | Descript-compatible adapter and public share-page endpoints; MCP agents use native Studio tools directly. |
| `/v1/fish-agent/*`, `/fish-agent/*`, `POST /v1/research` | WhatsApp/Fish adapter and preview routes. |
| `POST /v1/commissioning/runs`, `POST .../decisions`, `POST .../submit`, `GET .../brief`, `POST .../dispatch`, `GET .../receipts/{id}` | Human editorial review/dispatch workflow; read-only inspection is exposed via `list_commissions` and `get_commission` (use `video-studio commissioning` for review decisions). |
| `GET /health`, `GET /ready`, `GET /metrics`, `GET /llms.txt`, `GET /tools`, `GET /tools/{tool_slug}`, `POST /v1/public-tools/safe-zone/guide.png` | Operational probes, static/SEO HTML pages, and binary PNG guide downloads. |
