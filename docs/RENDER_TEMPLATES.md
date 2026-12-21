# Parameterized Render Templates (`{{merge}}`)

Tenant-scoped render templates let agents store validated `RenderSpec` blueprints containing typed `{{variable}}` placeholders and stamp single or batch videos via REST, CLI, or MCP.

## Endpoints

All endpoints require Bearer authentication (`TenantId`) and enforce cross-tenant `404` isolation.

| Method & Path | Status | Purpose |
|---|---|---|
| `POST /v1/render-templates` | `201` | Create a template (validates placeholder coverage and dry-run sample `RenderSpec`; `409` on duplicate name per tenant) |
| `GET /v1/render-templates` | `200` | List owned templates (`?limit=50&offset=0`), newest first |
| `GET /v1/render-templates/{id}` | `200` | Fetch one owned template (`404` cross-tenant) |
| `PATCH /v1/render-templates/{id}` | `200` | Update metadata, blueprint, or variables and increment `version` |
| `DELETE /v1/render-templates/{id}` | `204` | Delete an owned template (existing render jobs remain intact) |
| `POST /v1/render-templates/{id}/preview` | `200` | Dry-run `{{merge}}` substitution and return merged spec + validation result |
| `POST /v1/render-templates/{id}/render` | `202` | Merge variables and enqueue one `timeline_render` job (supports `Idempotency-Key`; `409` on mismatch) |
| `POST /v1/render-templates/{id}/batch` | `202` | Stamp JSON `rows[]` or `csv` text (1–100 rows) into `timeline_render` jobs (supports `Idempotency-Key` + quota pre-check) |

## Typed `{{merge}}` Variables

Supported variable types: `string`, `integer`, `number`, `boolean`, `color` (`#RRGGBB[AA]`), and `uuid`.

- **Whole-string placeholders** (`"duration_ms": "{{clip_ms}}"`) substitute the typed JSON scalar directly (`int`, `float`, `bool`, `str`).
- **Embedded placeholders** (`"text": "Episode #{{ep}}: {{headline}}"`) interpolate string representations inside the string.
- If `variables` is omitted on create, every discovered `{{name}}` placeholder is automatically declared as a required `string`.

## CLI (`video-studio render-templates`)

```bash
video-studio render-templates create blueprint.json --name "Promo" --vars-file vars.json --json
video-studio render-templates list --json
video-studio render-templates show <id> --json
video-studio render-templates preview <id> --var headline="Launch" --var duration_ms=2500 --json
video-studio render-templates render <id> --var headline="Launch" --idempotency-key r1 --wait --download out.mp4 --json
video-studio render-templates batch <id> campaign.csv --idempotency-key b1 --json
video-studio render-templates delete <id> --yes --json
```

## MCP Tools

`list_render_templates`, `create_render_template`, `get_render_template`, `update_render_template`, `delete_render_template`, `preview_render_template`, `render_from_template`, `batch_render_from_template`, and `get_render`.
