# Webhook relay on Telnyx Edge Compute

A small edge function that gives Video Studio webhooks one fixed public URL
(`https://vs-webhook-relay-<id>.telnyxcompute.com`) and forwards them to the Video Studio API.
No ngrok, no tunnel process, no server to keep warm.

```
voice agent / telephony provider
        │  POST /v1/fish-agent/webhooks/inbound   (signed body)
        ▼
  vs-webhook-relay  (Telnyx Edge)      allow-list, size cap, timeout
        │  same path, same bytes, x-forwarded-* set
        ▼
  Video Studio API  (UPSTREAM_URL)     verifies the signature
```

## What it does

| Rule | Why |
|---|---|
| Forwards only the exact paths in `ALLOWED_PATHS` (default: the three voice-agent webhook paths), `POST` only | The relay is not a general proxy to the API. |
| Sends the body byte for byte | The API verifies an HMAC over the raw body. |
| Upstream address comes from `UPSTREAM_URL` only, `https` only | Nothing in a request can choose where the relay calls. |
| Always sets `x-forwarded-for`, `x-forwarded-host`, `x-forwarded-proto`; drops caller-supplied ones and cookies | The API treats a loopback call with no proxy headers as local. A relayed call must never look local. |
| Body limit 1 MB, upstream timeout 25 s, redirects not followed | Bounded cost; a signed body never goes to a host the config did not name. |
| Passes the upstream status and body through; `502` not reachable or redirected, `503` not configured, `504` timed out, `413` too large | The caller sees the API's real answer. |

The relay does not check signatures itself. The API stays the one place that holds the webhook secret.

## Configuration

| Name | Where | Required | Meaning |
|---|---|---|---|
| `UPSTREAM_URL` | `telnyx.toml` `[env_vars]` | yes | Base URL of the Video Studio API, `https://…` |
| `ALLOWED_PATHS` | `telnyx.toml` `[env_vars]` | no | Comma-separated exact paths that replace the default list |
| `UPSTREAM_TIMEOUT_MS` | `telnyx.toml` `[env_vars]` | no | Upstream timeout, default `25000` |

No secret is necessary for the relay itself.

## Test

```bash
cd deploy/telnyx-edge-relay
npm install
npm test          # 12 tests, Node 24+, no network
npm run typecheck
```

## Deploy (needs a Telnyx account)

1. Install the CLI: download `telnyx-edge` for your platform from
   <https://github.com/team-telnyx/edge-compute/releases>, check it against the `SHA256SUMS` file, and put it on `PATH`.
2. Log in: `telnyx-edge auth api-key set <key>` (key from <https://portal.telnyx.com/api-keys>).
3. Create the function once: `telnyx-edge new-func -l ts -n vs-webhook-relay` in an empty directory. Copy the
   `[edge_compute]` block it writes (`func_id`, `func_name`) into `telnyx.toml` here.
4. Set `UPSTREAM_URL` in `telnyx.toml`.
5. `telnyx-edge ship`. The command prints the public host name.
6. Check: `curl https://<host>/health` answers `ok`; a `POST` to a path that is not on the list answers `404`.
7. Give `https://<host>/v1/fish-agent/webhooks/inbound` (and `/events`, `/action`) to the provider as the webhook URLs.

Useful after that: `telnyx-edge logs`, `telnyx-edge deployments`, `telnyx-edge rollback`.

## Status

Built and unit-tested. Not deployed: steps 2 to 7 need a Telnyx API key. The pinned CLI version used to
write this was v0.5.17; the `telnyx.toml` keys follow the public `team-telnyx/telnyx-code-examples` edge
projects (MIT). No code from those examples is copied here.
