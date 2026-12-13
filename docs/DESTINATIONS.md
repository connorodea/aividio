# Ingest Transforms, Serve Asset Registry & Tenant Destinations

Video Studio provides production-grade media ingestion, durable asset hosting, and tenant-owned delivery pipelines so AI agents can normalize source media, retrieve stable asset metadata/URLs, and push finished renders directly to customer-owned storage or video hosting platforms.

## 1. Ingest Transforms (`POST /v1/ingest/transforms`)

Transcode a tenant-owned ready upload (`upload_id`) or a public HTTPS source (`url`) into normalized renditions registered automatically in the durable Serve asset registry.

Supported transform kinds:

| Kind | Output | Key options |
|---|---|---|
| `cfr_proxy` | Constant-frame-rate H.264/AAC MP4 (`yuv420p`, `+faststart`, even dims) | `fps` (1–120, default `30`), `max_width` (`1280`), `max_height` (`720`), optional explicit even `width`/`height`, `crf` (`23`), `preset` |
| `extract_audio` | Uncompressed PCM WAV (`pcm_s16le`) | `sample_rate` (`16000\|22050\|44100\|48000`, default `48000`), `channels` (`1\|2`, default `2`), optional `normalize_lufs` |
| `thumbnail` | Single JPEG or PNG frame | `at_s` (seconds, default `0.0`), optional `width`, `format` (`jpg\|png`) |
| `contact_sheet` | Tiled sprite sheet + frame timestamps metadata | `columns` (1–10, default `4`), `rows` (1–10, default `3`), `tile_width` (64–640, default `320`), `format` (`jpg\|png`) |

Every remote URL fetch and redirect hop (max 3 hops) is checked with `netguard.py` (HTTPS only, no embedded credentials, public IP addresses only, connected directly to the verified IP to prevent DNS rebinding). Non-HTTPS, `file://`, private-IP, loopback, or malicious redirects return HTTP `422`.

```bash
video-studio ingest transform \
  --upload-id <upload-uuid> \
  --cfr-proxy --fps 30 \
  --extract-audio --sample-rate 48000 \
  --thumbnail --at-s 1.0 \
  --contact-sheet --columns 4 --rows 3 \
  --retention-ttl-s 86400 \
  --json
```

## 2. Durable Serve Asset Registry (`/v1/serve/*`)

Unlike ephemeral per-job signed links, Serve assets persist durable metadata (codec, dimensions, fps, duration, byte size, SHA-256, signed/CDN URLs, and optional retention TTL) in the `serve_assets` table.

- `GET /v1/serve/assets` — List tenant-owned Serve assets (`kind`, `job_id`, `include_expired`, `limit`).
- `GET /v1/serve/assets/{asset_id}` — Inspect one asset with fresh `signed_url` and optional `cdn_url` (when `VS_CDN_BASE_URL` is configured).
- `GET /v1/serve/renders/{render_id}` — Look up durable Serve assets and destination delivery receipts for a render job (auto-registers finished render outputs on first lookup).
- `DELETE /v1/serve/assets/{asset_id}` — Delete the asset row and its stored bytes.
- `GET /v1/serve/media/{token}` — Stream asset bytes authorized by its HMAC-signed token.

Retention policies are enforced automatically by the worker periodic sweep (`expire_serve_assets`) and optional `VS_SERVE_DEFAULT_RETENTION_TTL_S`. Cross-tenant asset or render lookups always return HTTP `404`.

```bash
video-studio serve list --json
video-studio serve show <asset-id> --json
video-studio serve render <render-id> --json
video-studio serve delete <asset-id> --yes --json
```

## 3. Tenant-Owned Encrypted Destinations (`/v1/destinations/*`)

Push finished renders directly to tenant-owned destinations referenced in `RenderSpec.output.destinations[]`.

Supported destination kinds:

| Kind | Non-secret `config` | Encrypted `credentials` |
|---|---|---|
| `s3` | `bucket`, `region`, optional `prefix`, optional `endpoint_url` | `access_key_id`, `secret_access_key`, optional `session_token` |
| `r2` | `account_id`, `bucket`, optional `prefix`, optional `endpoint_url` | `access_key_id`, `secret_access_key` |
| `gcs` | `bucket`, optional `prefix`, optional `endpoint_url` | `bearer_token` (REST JSON media upload) **or** `access_key_id` + `secret_access_key` (S3-compatible HMAC) |
| `azure_blob` | `account_name`, `container`, optional `prefix`, optional `endpoint_url` | `sas_token` **or** `account_key` (SharedKey HMAC-SHA256) |
| `mux` | optional `playback_policy` (`public\|signed`), optional `endpoint_url` | `token_id`, `token_secret` |
| `vimeo` | optional `privacy` (`anybody\|nobody\|unlisted\|disable`), optional `endpoint_url` | `access_token` |
| `http_push` | `url`, optional `method` (`POST\|PUT`), optional non-auth `headers` | optional `signing_secret` (auto-generated if omitted), optional `bearer_token` |

### Security & Delivery Guarantees

1. **Encryption at rest:** All credentials are encrypted with `tenant_secrets.seal` (AES-256-GCM with HKDF-SHA256 derived from `VS_SIGNING_SECRET` and bound to `tenant_id` as AAD). Credentials are never echoed in API responses, validation errors, or logs. Sensitive keys placed in `config` are rejected with HTTP `422`.
2. **SSRF protection:** Every user-supplied `url` / `endpoint_url` and every HTTP redirect hop (max 3 hops) is validated with `netguard.py` (HTTPS only, public IPs only, no embedded credentials, pinned IP connection). Private/loopback/`file://` URLs and redirects are rejected with HTTP `422`.
3. **Signed HTTP push:** `http_push` requests include `X-VS-Delivery`, `X-VS-Job-ID`, `X-VS-Filename`, `X-VS-SHA256`, and `X-VS-Signature: t=<unix>,v1=<hmac_sha256>`.
4. **Durable receipts & retries:** Each delivery records a `destination_deliveries` receipt (`status`, `attempts`, `remote_key`, `remote_url`, `last_status_code`, `last_error`, `receipt`). Transient 5xx/429/timeout errors schedule exponential backoff retries (`15s, 60s, 300s, 1800s, 7200s`, up to 6 attempts) via the worker sweep or on-demand via `POST /v1/destinations/deliveries/{delivery_id}/retry`.

### Wiring into `RenderSpec`

```json
{
  "schema_version": "1",
  "output": {
    "width": 1080,
    "height": 1920,
    "fps": 30,
    "format": "mp4",
    "destinations": [
      {
        "destination_id": "00000000-0000-4000-8000-000000000001",
        "path": "campaigns/launch-v1.mp4"
      }
    ]
  },
  "tracks": []
}
```

### CLI & MCP

```bash
video-studio destinations create prod-s3 --kind s3 \
  --bucket my-renders --region us-east-1 --prefix exports \
  --credentials '{"access_key_id":"...","secret_access_key":"..."}' --json
video-studio destinations list --json
video-studio destinations show <destination-id> --json
video-studio destinations deliveries <destination-id> --json
video-studio destinations retry <delivery-id> --json
video-studio destinations delete <destination-id> --yes --json
```

MCP tools: `create_ingest_transform`, `list_serve_assets`, `get_serve_asset`, `get_serve_render_assets`, `delete_serve_asset`, `list_destinations`, `create_destination`, `get_destination`, `delete_destination`, `list_destination_deliveries`, `retry_destination_delivery`.
