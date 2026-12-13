# Domain Cutover Runbooks: `studio.medicalrxlab.com` -> `studio.aividio.com`

The production domain cutover from `https://studio.medicalrxlab.com` to `https://studio.aividio.com` on `HetznerVS`
(`167.233.172.188`, `/opt/video-studio`) is split into **two strictly separated runbooks** so read-only validation can
never be confused with live state-mutating operations:

| Artifact | Mode | Purpose |
|---|---|---|
| [`docs/DOMAIN_CUTOVER_PREFLIGHT.md`](DOMAIN_CUTOVER_PREFLIGHT.md) | **100% Read-Only / Dry-Run** | Local repo consistency checks (`scripts/domain_cutover_preflight.sh`), optional read-only `--check-host` SSH snippet check, offline `promtool` validation, read-only `dig` checks, Let's Encrypt staging dry-run, and `wrangler deploy --dry-run`. Safe to run at any time with zero production impact. |
| [`docs/DOMAIN_CUTOVER_LIVE.md`](DOMAIN_CUTOVER_LIVE.md) | **Owner-Gated Live Execution** | State-mutating cutover phases (DNS, Resend sender verification, Nginx install, HTTPS 443 301 `certbot --nginx` provisioning, `.env` + container recreate, monitoring, Cloudflare Uptime Worker deploy, external webhooks), post-cutover verification, and explicit **DNS / Nginx / TLS / App rollback** procedures. Every mutating step is marked `[WRITE — owner approval required]`. |

> **Stop condition:** Do **not** execute [`docs/DOMAIN_CUTOVER_LIVE.md`](DOMAIN_CUTOVER_LIVE.md) until:
> 1. `scripts/domain_cutover_preflight.sh` passes locally (and `--check-host` confirms `/etc/nginx/snippets/vs-security.conf` on `HetznerVS`),
> 2. DNS update authorization (GoDaddy / Cloudflare) and Resend sender domain verification for `aividio.com` (`studio@aividio.com`) are ready, and
> 3. Connor has given explicit written approval for the live cutover window.

## Host & Origin Architecture

| Hostname | Role | Target | Notes |
|---|---|---|---|
| `studio.aividio.com` | **Primary Studio web UI + API** | `167.233.172.188` (`HetznerVS`) | Canonical `VS_PUBLIC_BASE_URL` (`https://studio.aividio.com`). Serves dashboard (`:3100`) and API (`/v1/`, `/health`, `/ready`, `/llms.txt` -> `:8080`). |
| `studio.medicalrxlab.com` | **Legacy 301 redirect host** | `167.233.172.188` (`HetznerVS`) | Kept in DNS and nginx with a valid TLS cert on port 443; answers `301 Moved Permanently` -> `https://studio.aividio.com$request_uri` on both HTTP (80) and HTTPS (443). |
| `aividio.com` (apex) | **Web / marketing apex** | `167.233.172.188` or external host | See Option A vs. Option B in [`docs/DOMAIN_CUTOVER_LIVE.md`](DOMAIN_CUTOVER_LIVE.md). |
| `www.aividio.com` | **Alias for apex** | `CNAME` -> `aividio.com` | Redirects to `https://aividio.com` or `https://studio.aividio.com`. |
| `fish-preview.aividio.com` | **Optional local dev preview tunnel** | Cloudflare Tunnel `filmfusion-fish-preview` | Replaces `fish-preview.medicalrxlab.com` (`docs/FISH_WHATSAPP_AGENT.md`). |
