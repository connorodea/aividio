# Automation Integrations (Zapier, Make, and n8n)

Video Studio ships free, MIT-licensed connector artifacts, runtime adapters, signed REST Hook subscriptions, CLI commands, GraphQL fields, and MCP tools for **n8n**, **Make**, and **Zapier**.

> **Marketplace publication gate:** Local connector packages and submission manifests live in `integrations/` and can also be exported dynamically from any running server via `GET /v1/integrations/connectors/{connector}` or `video-studio integrations export`. Publishing listings to the public Zapier, Make, or npm/n8n marketplaces requires explicit owner approval and is intentionally not automated.

## Local Artifacts

| Platform | Artifact Path | License | Actions | Instant Trigger |
|---|---|---|---|---|
| **n8n** | `integrations/n8n/` (`package.json`, `videoStudioApi.credentials.json`, `VideoStudio.node.json`, `VideoStudioTrigger.node.json`) | MIT (free community node) | `job:create`, `job:get`, `job:listFiles` | `videoStudioTrigger` (REST Hook) |
| **Make** | `integrations/make/make-custom-app.json` | MIT | `createJob`, `getJob`, `listTemplates`, `listVoices` RPCs | `jobFinished` (instant webhook) |
| **Zapier** | `integrations/zapier/zapier-app-definition.json` | MIT | `create_job` | `job_finished` (REST Hook + `performList` fallback) |

Every artifact is generated from `src/video_studio/automation_connectors.py` and verified by `validate_connector_descriptors()` against the server's live templates (`templates.TEMPLATES`), Kokoro voices (`voices.py`), HTTPS endpoint rules, and unsubscribe placeholder syntax.

## Security & Tenant Isolation

1. **Bearer API Key auth:** All connector actions and REST Hook subscribe/unsubscribe calls authenticate with `Authorization: Bearer <api-key>`.
2. **Signed webhooks (`X-VS-Signature`):** Create a tenant signing secret once with `POST /v1/webhooks/secret` (or `video-studio webhooks secret create`). Every REST Hook delivery is signed using `t=<unix_ts>,v1=<hmac_sha256_hex>` over `<t>.<raw_body>`, with constant-time `hmac.compare_digest` verification and a 300-second replay window.
3. **At-least-once deduplication (`X-VS-Delivery`):** Receivers deduplicate retries on `(tenant_id, connector, delivery_id)` via `X-VS-Delivery`.
4. **SSRF & DNS-rebinding defense:** Every `target_url` must be `https://`, contain no embedded credentials, and resolve exclusively to public IP addresses via `netguard.public_addresses`. Outbound delivery connects directly to the checked IP with `Host` + TLS `sni_hostname`, `follow_redirects=False`, and `trust_env=False`. Query tokens and secrets are scrubbed from stored URLs and error logs.
5. **Strict 404 tenant isolation:** Another tenant's API key always receives HTTP `404` (never `403`) on `GET / DELETE / deliveries / test` for any subscription ID.

## REST Hook Lifecycle

1. Create a webhook signing secret once:
   ```bash
   video-studio webhooks secret create --yes --json
   ```
2. Register a REST Hook subscription (or let n8n / Make / Zapier call `POST /v1/webhooks/subscriptions` automatically when activating a workflow):
   ```bash
   video-studio integrations subscriptions create \
     --connector zapier \
     --target-url https://hooks.zapier.com/hooks/catch/12345/abcdef \
     --event job.succeeded --event job.failed --json
   ```
3. Create a job via `POST /v1/jobs` (with `Idempotency-Key` for safe retries). When the job reaches a terminal state (`succeeded`, `failed`, or `cancelled` -> normalized to `job.canceled`), the worker webhook sweep delivers a signed event to every matching active subscription for that tenant, once per `(subscription_id, job_id)`.
4. Send a signed synthetic test event or inspect sanitized delivery logs:
   ```bash
   video-studio integrations subscriptions test <subscription_id> --yes --json
   video-studio integrations subscriptions deliveries <subscription_id> --json
   ```
5. Verify a captured `X-VS-Signature` header and body against your tenant secret:
   ```bash
   video-studio integrations verify-webhook --signature "t=...,v1=..." --body-file payload.json --json
   ```
6. Unsubscribe cleanly (what Zapier `performUnsubscribe`, Make `detach`, and n8n `webhookMethods.default.delete` call):
   ```bash
   video-studio integrations subscriptions delete <subscription_id> --yes --json
   ```

## Polling Fallback for Zapier

Zapier's `job_finished` trigger includes `performList` pointing to `GET /v1/jobs?status=succeeded&limit=10` so Zapier can load real sample records during Zap setup before a webhook fires.

## CLI, GraphQL, and MCP Parity

- **CLI (`video-studio integrations`):** `connectors`, `export`, `validate`, `verify-webhook`, and `subscriptions list|create|show|delete|deliveries|test` (all support `--json` and non-interactive `--yes`).
- **GraphQL (`/v1/graphql`):** `webhookSubscriptions`, `webhookSubscription`, `webhookSubscriptionDeliveries`, `createWebhookSubscription`, `deleteWebhookSubscription`, plus `jobs(status: ...)` filtering.
- **MCP (`video-studio-mcp`):** `list_integration_connectors`, `get_integration_connector`, `validate_integration_connectors`, `list_webhook_subscriptions`, `get_webhook_subscription`, `create_webhook_subscription`, `delete_webhook_subscription`, `list_webhook_subscription_deliveries`, `test_webhook_subscription`.
