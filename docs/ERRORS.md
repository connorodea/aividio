# Video Studio API Error Catalog

Every native Video Studio API error (`4xx` and `5xx`) returns a uniform, machine-readable JSON envelope alongside the legacy top-level `detail` field for backward compatibility.

## Envelope Format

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

### Fields

| Field | Type | Always present | Description |
|---|---|---|---|
| `detail` | `string \| array \| object` | Yes | Legacy top-level FastAPI detail payload kept for backward compatibility. |
| `error.code` | `string` (`snake_case`) | Yes | Stable machine-readable error code from the catalog below. |
| `error.message` | `string` | Yes | Human-readable summary of the error (never leaks stack traces or submitted secrets). |
| `error.status` | `integer` | Yes | HTTP status code (`400`–`599`), matching the HTTP response status. |
| `error.retryable` | `boolean` | Yes | `true` when retrying the same request later (honoring `Retry-After` if present) may succeed. |
| `error.request_id` | `string` | Yes | Request correlation identifier matching the `X-Request-ID` response header. |
| `error.details` | `object` | No | Optional structured context (omitted when absent), such as `{"errors": [...]}` for validation failures, `{"retry_after_s": <int>}` when `Retry-After` is set, or conflict metadata (e.g. `existing_id`). |

## Request Correlation (`X-Request-ID`)

- Clients may send an `X-Request-ID` header matching `^[A-Za-z0-9._-]{8,64}$`. Valid IDs are echoed in both the `X-Request-ID` response header and `error.request_id`.
- When `X-Request-ID` is omitted or invalid, the server generates a 32-character lowercase hexadecimal UUID and returns it in both `X-Request-ID` and `error.request_id`.
- `X-Request-ID` is always present, including on `429` rate-limit responses, `503` overload responses, and unhandled `500` internal errors.

## Validation Errors and Secret Safety

All `422` validation errors pass through `video_studio.validation_errors.public_errors`:

```json
{
  "detail": [
    {
      "loc": ["body", "topic"],
      "msg": "String should have at least 3 characters",
      "type": "string_too_short"
    }
  ],
  "error": {
    "code": "validation_error",
    "message": "Request validation failed",
    "status": 422,
    "retryable": false,
    "request_id": "trace-ABC.123",
    "details": {
      "errors": [
        {
          "loc": ["body", "topic"],
          "msg": "String should have at least 3 characters",
          "type": "string_too_short"
        }
      ]
    }
  }
}
```

Submitted values (`input`), Pydantic `ctx`, `url`, and unvalidated extra field names are stripped so secrets, tokens, and credential-bearing URLs are never echoed in error responses.

## Stable Error Codes

| Code | HTTP Status | Retryable | Meaning & Recommended Client Action |
|---|---|---|---|
| `bad_request` | `400` | `false` | Malformed request or invalid query/header/webhook payload. Fix the request before retrying. |
| `unauthorized` | `401` | `false` | Missing, malformed, unknown, or revoked Bearer API key or metrics token. Do not retry with the same credentials. |
| `payment_required` | `402` | `false` | Billing or payment action is required before proceeding. |
| `forbidden` | `403` | `false` | Caller is authenticated (or presented a signed URL) but is not allowed to perform the action, or a signed token is invalid/expired. |
| `not_found` | `404` | `false` | The route or resource does not exist, or belongs to another tenant. |
| `method_not_allowed` | `405` | `false` | The HTTP method is not supported for this endpoint. |
| `request_timeout` | `408` | `true` | The request timed out before completing. Safe to retry (use `Idempotency-Key` on creates). |
| `conflict` | `409` | `false` | Resource state conflict (for example: job already running/finished, API key already revoked, duplicate resource slug/intent, upload not ready). |
| `idempotency_conflict` | `409` | `false` | An `Idempotency-Key` was reused with different request parameters, or a concurrent request with the same key is still in flight. |
| `gone` | `410` | `false` | The resource or job artifacts were permanently deleted or expired. |
| `payload_too_large` | `413` | `false` | The uploaded file, chunk, font, clip, or request payload exceeds the server's byte limit. |
| `unsupported_media_type` | `415` | `false` | The request `Content-Type` is not supported by this endpoint. |
| `validation_error` | `422` | `false` | Input failed schema, domain, or database storage validation. Inspect `error.details.errors` (or `error.message`) and fix the input. |
| `rate_limited` | `429` | `true` | Per-key token-bucket rate limit exceeded (`read`, `write`, `upload`, `export`, `studio`, or `llm` tier). Wait `Retry-After` seconds (`error.details.retry_after_s`) and replay. |
| `concurrency_limit_reached` | `429` | `true` | Tenant already has `max_concurrent_jobs` unfinished jobs. Wait `Retry-After` (30s) or cancel a running job, then replay with the same `Idempotency-Key`. |
| `quota_exceeded` | `429` | `true` | Plan monthly render seconds quota, monthly LLM call budget, batch queue cap, or pending resource cap exceeded. Wait until `Retry-After` (if set) or free capacity / reduce batch size. |
| `client_error` | `4xx` | `false` | Fallback code for uncommon `4xx` responses not listed above. |
| `internal_error` | `500` | `true` | Unexpected server error. Stack traces and internal details are logged server-side under `request_id` and never sent to clients. Retry with exponential backoff. |
| `bad_gateway` | `502` | `true` | An upstream provider or integration returned an invalid response. Retry later. |
| `service_unavailable` | `503` | `true` | A feature is not configured/enabled, or an upstream service/job queue is temporarily unavailable. Check `Retry-After` if present. |
| `database_unavailable` | `503` | `true` | The API could not reach the database (`Retry-After: 5`). Retry after waiting. |
| `server_busy` | `503` | `true` | The server reached its in-flight request limit (`VS_API_MAX_INFLIGHT`) or exhausted the DB connection pool (`Retry-After: 1`). Retry after waiting. |
| `storage_unavailable` | `503` | `true` | Server storage (`VS_DATA_DIR`) is not writable (`Retry-After: 30`). Retry after waiting. |
| `gateway_timeout` | `504` | `true` | An upstream provider or dependency timed out. Retry with backoff. |

## Notes on Compatibility Surfaces

- **Descript compatibility adapter (`/v1/descript/*`)**: Preserves its `DescriptError` (`{"error": "<code_str>", "message": "..."}`) wire format and published OpenAPI response set (without injecting extra `500`/`default` OpenAPI entries) for `400/401/403/404/409/429` responses per the Descript adapter contract, while unhandled runtime `500` errors still return the uniform `ErrorResponse` envelope with `X-Request-ID`.
- **Readiness probe (`GET /ready`)**: Returns its dedicated health/dependency status object (`{"status": "degraded", "database": ..., "redis": ..., "storage": ..., "config": ...}`) on `503` so health checkers can inspect per-dependency status directly.
