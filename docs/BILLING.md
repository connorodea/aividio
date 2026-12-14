# Self-Serve Purchase Funnel, Polar Billing, and Entitlements

AIVIDIO supports a passwordless, merchant-of-record checkout and instant-access funnel powered by **Polar (polar.sh)** by default (`VS_PAYMENTS_PROVIDER=polar`), while keeping **Stripe** (`VS_PAYMENTS_PROVIDER=stripe`) working for legacy deployments.

## Purchase & Access Flow

```
Visitor on /pricing (dark landing, live cached Polar price on primary CTA)
  │
  ├─ Clicks "Get AIVIDIO – <price>" (NO account form before paying)
  │    └─ POST /api/billing/checkout
  │         ├─ Anonymous  ──▶ POST /v1/billing/public-checkout ──▶ Polar POST /v1/checkouts/
  │         └─ Signed in  ──▶ POST /v1/billing/checkout        ──▶ Polar POST /v1/checkouts/
  │
  ├─ Completes payment on Polar hosted checkout (one dark page: order summary, email, card, Pay now)
  │    ├─ Polar redirects browser ──▶ /welcome?checkout_id={CHECKOUT_ID}
  │    │    └─ POST /api/auth/welcome ──▶ POST /v1/auth/welcome/exchange
  │    │         ├─ Server verifies checkout_id via Polar GET /v1/checkouts/{id}
  │    │         ├─ Provisions/activates Tenant + passwordless owner User + polar_customer_id
  │    │         ├─ Sets HttpOnly vs_session cookie (instant access, no password form)
  │    │         └─ Queues single-use magic sign-in link via Resend
  │    │
  │    └─ Polar sends signed webhook ──▶ POST /v1/billing/polar/webhook
  │         ├─ Verifies Standard Webhooks HMAC-SHA256 (webhook-id, webhook-timestamp, webhook-signature)
  │         ├─ Deduplicates atomically in billing_webhook_events (provider='polar', event_id)
  │         └─ Applies order.paid / subscription.* / order.refunded / refund.created
  │
  ├─ Guided 3-step first run on /welcome (<2 min, draft/stock-safe defaults)
  │    1. Describe a video  ──▶ 2. Pick a style  ──▶ 3. Render & download/share 9:16 MP4
  │
  └─ Returning users: /login ──▶ enter purchase email ──▶ magic link (/auth/magic?token=...)
```

## Payments Provider Abstraction

Select the active provider with `VS_PAYMENTS_PROVIDER=polar|stripe` (default: `polar`).

- **Polar (default)**:
  - Uses Polar REST API v1 directly via `httpx` (no extra SDK dependency).
  - Sandbox-first: `VS_POLAR_ENV=sandbox` (or `POLAR_ENV=sandbox`, default) calls `https://sandbox-api.polar.sh/v1`. `POLAR_ENV=production` (`https://api.polar.sh/v1`) is refused outside `VS_ENV=production`.
  - Prices are **never hard-coded**: `GET /v1/billing/plans` fetches live product prices from Polar's `GET /v1/products/{id}` API and caches them in memory (`300 s` TTL).
  - Manage / cancel links use Polar Customer Portal sessions (`POST /v1/customer-sessions/`).
- **Stripe (legacy)**:
  - Kept working end-to-end when `VS_PAYMENTS_PROVIDER=stripe` (or when only `VS_STRIPE_SECRET_KEY` is configured).
  - Live Stripe keys (`sk_live_...` / `rk_live_...`) are refused outside `VS_ENV=production`.

## Webhook Security & Lifecycle

### Polar (`POST /v1/billing/polar/webhook`)
- Verifies **Standard Webhooks** HMAC-SHA256 over `"{webhook-id}.{webhook-timestamp}.{raw_body}"` using `VS_POLAR_WEBHOOK_SECRET` / `POLAR_WEBHOOK_SECRET` (supports both `whsec_<base64>` and raw Polar secret strings, 300 s timestamp tolerance, constant-time comparison).
- Returns **HTTP 401** on missing, expired, or forged signatures.
- Deduplicates every `webhook-id` atomically in `billing_webhook_events` (`provider='polar'`); replays return `{"received": true, "applied": false, "replayed": true}` with zero side effects.
- Cross-tenant protection: explicit `metadata.tenant_id` pointing to a missing tenant or a tenant bound to a different `polar_customer_id` returns **HTTP 404** without modifying any tenant.
- Events handled:
  - `order.paid` → provisions/activates tenant (`billing_status = "active"`), assigns plan from product ID mapping, stores `polar_customer_id` and `polar_subscription_id`.
  - `subscription.created` / `subscription.updated` / `subscription.active`:
    - `active` / `trialing` → `billing_status = "active"`, updates `plan`
    - `past_due` → `billing_status = "past_due"` (keeps current `plan`)
    - `unpaid` / `incomplete` → `billing_status = "past_due"`, `plan = "free"`
    - `canceled` / `revoked` / `incomplete_expired` → `billing_status = "cancelled"`, `plan = "free"`, marks subscription terminal
  - `subscription.canceled` / `subscription.revoked` → `billing_status = "cancelled"`, `plan = "free"`, marks subscription terminal.
  - `order.refunded` / `refund.created` → full refund revokes entitlements (`billing_status = "cancelled"`, `plan = "free"`).

### Stripe (`POST /v1/billing/webhook`)
- Verifies Stripe `v1` HMAC-SHA256 signature, timestamp tolerance (300 s), and `livemode` parity; deduplicates in `stripe_events`.

## Entitlement Enforcement & Security Controls

Every authenticated `/v1/*` route **except** `/v1/auth/*`, `/v1/billing/*`, `/v1/media/*`, and public probes (`/health`, `/ready`, `/llms.txt`) returns HTTP `402 Payment Required` when `tenant.billing_status != "active"`.

- Unauthenticated `/v1/auth/*` and `/v1/billing/public-checkout` routes enforce per-IP (and per-email where applicable) token-bucket rate limits (HTTP `429` with `Retry-After`).
- Magic sign-in tokens (`purpose="magic_login"`) are single-use and consumed atomically (`UPDATE ... WHERE consumed_at IS NULL AND expires_at > now`).
- Passwordless Polar-provisioned users store the non-verifiable `!passwordless` sentinel, so password login always fails in constant time.
- Cookie-authenticated unsafe requests require same-origin headers (`Origin` / `Sec-Fetch-Site: same-origin`).
- Tokens, magic links, checkout IDs, and email addresses are never written to application logs.
- `web/proxy.ts` fails closed with HTTP `503` if `/v1/billing/status` is unreachable or returns 5xx.

## Owner Setup Steps (Polar Sandbox)

Follow these steps to wire up Polar sandbox checkout locally or on staging (no real charges):

1. **Create a Polar Sandbox Organization**
   - Go to [https://sandbox.polar.sh](https://sandbox.polar.sh) and sign in.
   - Create an organization (e.g., `AIVIDIO Sandbox`).
2. **Create Sandbox Products**
   - In Polar Sandbox Dashboard → **Products** → **Create Product**.
   - Create your **Pro** product (monthly recurring or one-time) and optionally your **Business / Studio** product.
   - Copy each product's UUID (`prod_...` or UUID shown in Polar product settings).
3. **Create an Organization Access Token**
   - Go to **Settings** → **Developers** → **Tokens** → **New Token**.
   - Grant scopes: `products:read`, `checkouts:read`, `checkouts:write`, `customers:read`, `customers:write`, `customer_sessions:write`, `subscriptions:read`, `orders:read`.
   - Copy the token (`polar_oat_...`).
4. **Create a Webhook Endpoint**
   - Go to **Settings** → **Webhooks** → **Add Endpoint**.
   - URL: `https://<your-api-origin>/v1/billing/polar/webhook` (for local dev, tunnel with Cloudflare Tunnel / ngrok to `http://localhost:8080/v1/billing/polar/webhook`).
   - Subscribe to events: `order.paid`, `order.refunded`, `refund.created`, `subscription.created`, `subscription.updated`, `subscription.active`, `subscription.canceled`, `subscription.revoked`.
   - Copy the generated webhook signing secret (`polar_whs_...` or `whsec_...`).
5. **Paste Configuration into `.env`** (never commit `.env`):
   ```bash
   VS_PAYMENTS_PROVIDER=polar
   VS_POLAR_ENV=sandbox
   VS_POLAR_ACCESS_TOKEN=polar_oat_...
   VS_POLAR_WEBHOOK_SECRET=polar_whs_...
   VS_POLAR_PRODUCT_IDS='{"pro":"<pro-product-id>","business":"<business-product-id>"}'
   ```
   *(Unprefixed aliases `POLAR_ENV`, `POLAR_ACCESS_TOKEN`, `POLAR_WEBHOOK_SECRET`, and `POLAR_PRODUCT_IDS` are also accepted.)*
6. **Verify Locally**
   - Start Postgres, Redis, the API (`uv run uvicorn video_studio.api:app --port 8080`), and Web (`cd web && npm run dev -- -p 3100`).
   - Open `http://localhost:3100/pricing`, verify the live Polar sandbox price appears on the primary CTA button, click **Get AIVIDIO – <price>**, complete Polar sandbox checkout with a test card, and confirm redirect to `/welcome?checkout_id=...` with instant access and the 3-step first video run.
7. **Going Live (Production Only)**
   - Repeat steps 1–4 on [https://polar.sh](https://polar.sh) (production), set `VS_ENV=production`, `VS_POLAR_ENV=production`, production `VS_POLAR_ACCESS_TOKEN`, `VS_POLAR_WEBHOOK_SECRET`, `VS_POLAR_PRODUCT_IDS`, `VS_RESEND_API_KEY`, and `VS_AUTH_EMAIL_FROM`.

## Environment Variables

| Variable (Alias) | Default | Description |
|---|---|---|
| `VS_PAYMENTS_PROVIDER` | `polar` | Active checkout provider (`polar` or `stripe`). |
| `VS_POLAR_ENV` (`POLAR_ENV`) | `sandbox` | Polar API environment: `sandbox` (`https://sandbox-api.polar.sh`) or `production` (`https://api.polar.sh`, only allowed in `VS_ENV=production`). |
| `VS_POLAR_ACCESS_TOKEN` (`POLAR_ACCESS_TOKEN`) | *(empty)* | Polar Organization Access Token. Billing stays disabled until set. |
| `VS_POLAR_WEBHOOK_SECRET` (`POLAR_WEBHOOK_SECRET`) | *(empty)* | Standard Webhooks signing secret for `POST /v1/billing/polar/webhook`. Required in production when `VS_POLAR_ACCESS_TOKEN` is set. |
| `VS_POLAR_PRODUCT_IDS` (`POLAR_PRODUCT_IDS`) | *(empty)* | Catalog-to-Polar-product mapping as JSON (`{"creator":"...","creator_annual":"...","pro":"...","pro_annual":"...","business":"...","business_annual":"...","topup_s":"...","topup_m":"...","topup_l":"...","self_hosted":"..."}`) or `key=id` pairs. |
| `VS_STRIPE_SECRET_KEY` | *(empty)* | Legacy Stripe secret key (`sk_test_...` in dev/test, `sk_live_...` in production). |
| `VS_STRIPE_WEBHOOK_SECRET` | *(empty)* | Legacy Stripe webhook signing secret (`whsec_...`). |
| `VS_STRIPE_PRICE_PRO` / `VS_STRIPE_PRICE_BUSINESS` | *(empty)* | Explicit legacy Stripe Price IDs. |
| `VS_STRIPE_LOOKUP_PRO` / `VS_STRIPE_LOOKUP_BUSINESS` | `vs_pro_monthly` / `vs_business_monthly` | Legacy Stripe price lookup keys. |
| `VS_STRIPE_PLANS_JSON` | *(empty)* | Optional JSON overrides for plan display copy. |
| `VS_AUTH_SESSION_TTL_S` | `604800` (7 days) | Lifetime in seconds for `vs_session` browser cookies. |
| `VS_AUTH_TOKEN_TTL_S` | `86400` (24 hours) | Lifetime in seconds for auth tokens (magic sign-in requests cap at 15 min). |
| `VS_AUTH_EMAIL_FROM` | *(empty)* | `From` address for Resend magic-link and transactional auth emails (required in production). |
| `VS_RESEND_API_KEY` | *(empty)* | Resend API key (required in production; suppressed safely in dev/test). |

## Auth & Billing Endpoints

- `GET /v1/billing/plans` — public catalog of hosted plans (`free`, `creator`, `pro`, `business`, monthly + annual), one-time credit top-up packs (`topup_s`, `topup_m`, `topup_l`), and `self_hosted` commercial license with live cached Polar prices (never hard-coded) and quota/credit entitlements. Supports `?kind=subscription|topup|license` and `?interval=month|year|one_time`.
- `GET /v1/billing/usage` — authenticated workspace billing usage: render minutes used vs plan + active top-up bonus render seconds, AI credits used vs plan + unexpired top-up credits, per-source spend breakdown, and recent `billing_credit_ledger` entries (exempt from 402).
- `GET /v1/billing/status` — authenticated plan, provider, `billing_status`, `active`, top-up balances, limits, and usage (exempt from 402).
- `POST /v1/billing/public-checkout` — public Polar checkout start (no account form before paying; IP rate-limited).
- `POST /v1/billing/checkout` — authenticated Polar or Stripe checkout start (supports `creator`, `pro`, `business`, `*_annual`, `self_hosted`, plus `interval: month|year`).
- `POST /v1/billing/topup` — authenticated one-time Polar checkout for credit top-up packs (`topup_s`, `topup_m`, `topup_l`; 12-month rollover).
- `POST /v1/billing/portal` — Polar Customer Portal or Stripe Billing Portal session.
- `POST /v1/billing/polar/webhook` — Standard Webhooks signed Polar webhook receiver (idempotent subscription updates + idempotent `billing_credit_ledger` top-up grants/refund clawbacks keyed on Polar `order_id`).
- `POST /v1/billing/webhook` — signed legacy Stripe webhook receiver.
- `POST /v1/auth/welcome/exchange` — server-verify Polar `checkout_id`, issue `vs_session` cookie, email magic sign-in link.
- `POST /v1/auth/magic-link/request` — request a single-use passwordless magic sign-in link (`202` anti-enumeration).
- `POST /v1/auth/magic-link/verify` — consume magic link atomically and set `vs_session` cookie.
- `GET /v1/auth/me` — authenticated account and billing status (exempt from 402).
- `POST /v1/auth/logout` — revoke session and clear `vs_session` cookie.

## Pricing & Billing v2 Plan Quotas (VS-10-002)

Approved from `docs/audits/2026-12-13-cost-and-pricing-proposal.md` (retail prices live solely in Polar / config, never hard-coded in source):

| Tier | Render Minutes / Mo | Max Video Length | Max Resolution | Included AI Credits (`1 cr = $0.01`) | Concurrency |
|---|---:|---:|---|---:|---:|
| `free` | 5 min (300 s) | 60 s | 1080p | 10 ($0.10) | 1 |
| `creator` | 60 min (3,600 s) | 3 min (180 s) | 1080p | 450 ($4.50) | 2 |
| `pro` | 200 min (12,000 s) | 10 min (600 s) | 1440p (2K) | 1,300 ($13.00) | 3 |
| `business` | 600 min (36,000 s) | 30 min (1,800 s) | 2160p (4K) | 3,200 ($32.00) | 10 |
| `self_hosted` | Unlimited | 30 min (1,800 s) | 2160p (4K) | BYOK | 10 |

One-time Top-Up Packs (12-month rollover, idempotent per Polar order ID in `billing_credit_ledger`):
- `topup_s`: +400 AI credits ($4.00) + 30 bonus render minutes (+1,800 s)
- `topup_m`: +1,100 AI credits ($11.00) + 90 bonus render minutes (+5,400 s)
- `topup_l`: +2,900 AI credits ($29.00) + 250 bonus render minutes (+15,000 s)

CLI & MCP:
- CLI (Whop style, `--json` / `--format table|json|jsonl`): `video-studio billing plans|usage|topup|status|checkout|portal`
- MCP (read-only): `list_billing_plans`, `get_billing_status`, `get_billing_usage`

## Web Routes

- `/pricing` — AIVIDIO dark product-first landing & pricing funnel with live Polar price CTA -> Polar hosted checkout.
- `/welcome?checkout_id=...` — instant post-payment activation ("You're in") + guided 3-step first video run (`Describe` → `Pick style` → `Render & download/share`).
- `/login` — passwordless magic sign-in link (plus API key tab for CLI/agents).
- `/signup` — redirects buyers cleanly into the no-form Polar checkout flow (`/pricing`).
- `/auth/magic?token=...` — consumes a magic sign-in link and enters the studio.
- `/billing/success` & `/billing/cancel` — post-checkout status fallbacks (forwards `?checkout_id=...` directly to `/welcome`).
