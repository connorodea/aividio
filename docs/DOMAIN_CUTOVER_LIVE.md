# Domain Cutover Live Runbook (Owner-Gated): `studio.medicalrxlab.com` -> `studio.aividio.com`

> **DANGER — LIVE PRODUCTION RUNBOOK (OWNER APPROVAL REQUIRED).**
> Do **NOT** execute any step marked **[WRITE — owner approval required]** without:
> 1. Completing [`docs/DOMAIN_CUTOVER_PREFLIGHT.md`](DOMAIN_CUTOVER_PREFLIGHT.md) (`scripts/domain_cutover_preflight.sh`
>    green, including `--check-host` confirming `/etc/nginx/snippets/vs-security.conf` on `HetznerVS`),
> 2. Confirmed DNS management access for `aividio.com` (GoDaddy / Cloudflare) and Resend sender domain verification for
>    `aividio.com` (`studio@aividio.com`), and
> 3. Explicit written authorization from Connor for the cutover window.
>
> Legend: every command that modifies DNS, TLS, Nginx, `.env`, containers, monitoring, Cloudflare Workers, or server
> files is marked **[WRITE — owner approval required]**. Unmarked steps are read-only verification checks.

---

## 1. Exact DNS Records (`aividio.com` & `medicalrxlab.com`)

Manage the `aividio.com` DNS zone (GoDaddy DNS or Cloudflare DNS). If using Cloudflare, **keep Cloudflare proxy OFF
(`DNS only` / grey cloud)** for `studio.aividio.com` (matching `deploy/server/README.md`) so:
- large multipart uploads up to `520m` (`/v1/studio/`, `/v1/assets`) are not rejected by Cloudflare's 100 MB body limit,
- `certbot --nginx` HTTP-01 challenges terminate directly on `HetznerVS`, and
- real client IPs reach Nginx and fail2ban directly.

### 1.1 Primary Studio Host (`aividio.com` zone)

| Type | Name | Content / Target | Proxy | TTL | Purpose |
|---|---|---|---|---|---|
| `A` | `studio` (`studio.aividio.com`) | `167.233.172.188` | **DNS only** (grey) | `300` (raise after soak) | Primary API + Studio dashboard on `HetznerVS` |
| `AAAA` | `studio` (`studio.aividio.com`) | *(omit unless IPv6 is enabled and verified on `HetznerVS`)* | DNS only | `300` | Only add if `ip -6 addr` shows public IPv6 and `ufw` allows v6 80/443 |

### 1.2 Apex `aividio.com` and `www.aividio.com`

**Option A — Apex `aividio.com` served by `HetznerVS`:**

| Type | Name | Content / Target | Proxy | TTL | Purpose |
|---|---|---|---|---|---|
| `A` | `@` (`aividio.com`) | `167.233.172.188` | **DNS only** (grey) | `300` | Apex web app on `HetznerVS` |
| `CNAME` | `www` (`www.aividio.com`) | `aividio.com` | **DNS only** (grey) | `300` | `www` alias |

**Option B — Apex `aividio.com` hosted separately (e.g., Cloudflare Pages / Vercel):**

| Type | Name | Content / Target | Proxy | TTL | Purpose |
|---|---|---|---|---|---|
| `CNAME` (flattened) / `A` | `@` (`aividio.com`) | *(hosting provider target)* | Provider default | `300` | Marketing site; links CTA / login to `https://studio.aividio.com` |
| `CNAME` | `www` (`www.aividio.com`) | `aividio.com` | Provider default | `300` | `www` alias |

### 1.3 Legacy Host (`medicalrxlab.com` zone — DO NOT DELETE)

| Type | Name | Content / Target | Proxy | TTL | Purpose |
|---|---|---|---|---|---|
| `A` | `studio` (`studio.medicalrxlab.com`) | `167.233.172.188` | **DNS only** (grey) | `300` | **Must stay pointed at `HetznerVS`** so HTTPS (443) TLS handshake + `301` redirect to `https://studio.aividio.com` succeed and instant rollback remains possible. |

### 1.4 Resend Transactional & Alert Email DNS (`aividio.com` zone)

Alertmanager (`VS_ALERT_EMAIL_FROM`), Cloudflare Uptime Worker (`ALERT_FROM`), and production auth emails
(`VS_AUTH_EMAIL_FROM`) send from `aividio.com` (`studio@aividio.com`) via Resend:

1. **[WRITE — owner approval required]** Add `aividio.com` in the Resend dashboard (**Domains -> Add Domain**).
2. **[WRITE — owner approval required]** Create the exact `TXT` (DKIM `resend._domainkey.aividio.com`, SPF on
   `send.aividio.com`) and `MX` (`send.aividio.com`) records Resend generates in the `aividio.com` DNS zone.
3. **[WRITE — owner approval required]** Add a DMARC record if not already present:
   - `TXT` `_dmarc` -> `"v=DMARC1; p=quarantine; rua=mailto:dmarc@aividio.com"`
4. Wait until Resend shows `aividio.com` as **Verified** (read-only check).

---

## 2. Phase 0 — Pre-Cutover Host Backup & Staged Nginx Dry-Run

**Gate:** owner approval required before every step below (these write backup/scratch files on `HetznerVS`).

1. **[WRITE — owner approval required]** Snapshot current production Nginx site, snippets, Let's Encrypt directory,
   `.env`, and monitoring configs on `HetznerVS` so DNS/Nginx/TLS/App rollback is immediate:
   ```bash
   ssh HetznerVS 'sudo mkdir -p /root/domain-cutover-backup && \
     sudo cp -a /etc/nginx/sites-available/video-studio /root/domain-cutover-backup/nginx-video-studio.bak && \
     sudo cp -a /etc/nginx/snippets /root/domain-cutover-backup/nginx-snippets.bak && \
     sudo cp -a /etc/letsencrypt /root/domain-cutover-backup/letsencrypt.bak && \
     sudo cp -a /opt/video-studio/.env /root/domain-cutover-backup/.env.bak && \
     sudo chmod 600 /root/domain-cutover-backup/.env.bak && \
     sudo cp -a /opt/video-studio/monitoring /root/domain-cutover-backup/monitoring.bak'
   ```
2. **[WRITE — owner approval required]** Ensure `/etc/nginx/snippets/vs-security.conf` is present and matches
   `deploy/server/nginx/vs-security.conf` (only needed if `--check-host` reported it missing or drifted):
   ```bash
   scp deploy/server/nginx/vs-security.conf HetznerVS:/tmp/vs-security.conf
   ssh HetznerVS 'sudo install -o root -g root -m 644 /tmp/vs-security.conf /etc/nginx/snippets/vs-security.conf && \
     rm -f /tmp/vs-security.conf'
   ```
3. **[WRITE — owner approval required]** Stage and syntax-test the new Nginx config in `/tmp` **without** enabling or
   reloading it:
   ```bash
   sed 's/__DOMAIN__/studio.aividio.com/g' deploy/server/nginx-video-studio.conf \
     | ssh HetznerVS 'sudo tee /tmp/video-studio-aividio.conf >/dev/null'
   ssh HetznerVS 'sudo nginx -t'   # confirm current live config is clean before edits
   ssh HetznerVS 'sudo sh -c "cp /etc/nginx/nginx.conf /tmp/nginx-dryrun.conf && \
     sed -i \"s|/etc/nginx/sites-enabled/\*|/tmp/video-studio-aividio.conf|\" /tmp/nginx-dryrun.conf && \
     nginx -t -c /tmp/nginx-dryrun.conf && \
     rm -f /tmp/nginx-dryrun.conf"'
   ```

---

## 3. Phase 1 — Live DNS & Resend Verification

**Gate:** owner approval required before steps 1–2. Steps 3–5 are read-only.

1. **[WRITE — owner approval required]** Create the `A` record `studio.aividio.com -> 167.233.172.188` (TTL `300`,
   Cloudflare **DNS only** if on Cloudflare, or direct `A` record in GoDaddy DNS).
2. **[WRITE — owner approval required]** Create apex `aividio.com` and `www.aividio.com` records per Option A or
   Option B above.
3. Verify `studio.medicalrxlab.com` still resolves to `167.233.172.188` (do **not** remove it).
4. Verify propagation from two public resolvers:
   ```bash
   dig @1.1.1.1 +short A studio.aividio.com
   dig @8.8.8.8 +short A studio.aividio.com
   ```
   Both must return `167.233.172.188`.
5. Confirm `aividio.com` is **Verified** in Resend (read-only check) and run the Let's Encrypt staging dry-run from
   [`docs/DOMAIN_CUTOVER_PREFLIGHT.md`](DOMAIN_CUTOVER_PREFLIGHT.md) Section 6.2 before proceeding to Phase 2.

---

## 4. Phase 2 — Nginx Install, HTTPS 443 301 Certbot Provisioning, and App `.env` Cutover

**Gate:** owner approval required before every step below. Do not start Phase 2 until Phase 1 DNS propagation and
staging Certbot dry-run succeed.

> **Important note on HTTPS 443 for `studio.medicalrxlab.com`:**
> `deploy/server/nginx-video-studio.conf` intentionally defines `listen 80` on both `server` blocks so `nginx -t`
> succeeds before the new SAN certificate exists on disk. Because `00-default` (`vs-default-server.conf`) enforces
> `ssl_reject_handshake on` on port 443, execute Steps 1 and 2 back-to-back in the same terminal session so
> `certbot --nginx` immediately adds `listen 443 ssl` to **both** `studio.aividio.com` and the `studio.medicalrxlab.com`
> 301 redirect block (keeping any HTTPS gap to a few seconds).

1. **[WRITE — owner approval required]** Install the staged Nginx config, confirm `/etc/nginx/sites-enabled/00-default`
   is intact, validate, and reload:
   ```bash
   ssh HetznerVS 'sudo cp /tmp/video-studio-aividio.conf /etc/nginx/sites-available/video-studio && \
     sudo rm -f /tmp/video-studio-aividio.conf && \
     sudo test -e /etc/nginx/sites-enabled/00-default && \
     sudo nginx -t && sudo systemctl reload nginx'
   ```
2. **[WRITE — owner approval required]** Issue the production Let's Encrypt SAN certificate covering **both**
   `studio.aividio.com` and `studio.medicalrxlab.com` so **HTTPS port 443** serves the app on `studio.aividio.com` AND
   serves a valid TLS `301 Moved Permanently` redirect on `https://studio.medicalrxlab.com`:
   ```bash
   # Standard (Option B — apex hosted elsewhere):
   ssh HetznerVS 'sudo certbot --nginx --cert-name studio.aividio.com \
     -d studio.aividio.com -d studio.medicalrxlab.com'

   # Or Option A (if apex aividio.com + www.aividio.com are also served on HetznerVS):
   # ssh HetznerVS 'sudo certbot --nginx --cert-name studio.aividio.com \
   #   -d studio.aividio.com -d studio.medicalrxlab.com -d aividio.com -d www.aividio.com'
   ```
   Immediately inspect `/etc/nginx/sites-available/video-studio` to confirm `certbot --nginx` added `listen 443 ssl`
   to **both** `studio.aividio.com` and `studio.medicalrxlab.com` and that the `studio.medicalrxlab.com` 443 block
   still contains `return 301 https://studio.aividio.com$request_uri;`, then reload and verify renewal:
   ```bash
   ssh HetznerVS 'sudo grep -nE "server_name|listen 443|return 301|ssl_certificate" /etc/nginx/sites-available/video-studio'
   ssh HetznerVS 'sudo nginx -t && sudo systemctl reload nginx && sudo certbot renew --dry-run'
   ```
3. **[WRITE — owner approval required]** Update `/opt/video-studio/.env` (mode `600`) with the canonical domain and
   production Resend email settings (required by `VS_ENV=production` in `src/video_studio/config.py`):
   ```dotenv
   VS_PUBLIC_BASE_URL=https://studio.aividio.com
   VS_ALERT_EMAIL_FROM="Video Studio Alerts <studio@aividio.com>"
   VS_RESEND_API_KEY=<production Resend API key>
   VS_AUTH_EMAIL_FROM="AIVIDIO <studio@aividio.com>"
   ```
   - Leave `VS_BILLING_SUCCESS_URL` and `VS_BILLING_CANCEL_URL` unset (they auto-derive
     `https://studio.aividio.com/?billing=success` and `https://studio.aividio.com/?billing=cancelled`), or update them
     explicitly if overridden.
   - If `VS_STUDIO_WEB_ORIGIN` is explicitly set, update it to `https://studio.aividio.com` (or `https://aividio.com`).
4. **[WRITE — owner approval required]** Recreate `api`, `worker`, and `web` containers so they load the updated `.env`:
   ```bash
   ssh HetznerVS 'cd /opt/video-studio && \
     VS_IMAGE_TAG=$(cat CURRENT_TAG) docker compose -f compose.prod.yaml up -d api worker web'
   ```

---

## 5. Phase 3 — Monitoring, Cloudflare Uptime Worker, and External Webhooks

**Gate:** owner approval required before every step below.

1. **[WRITE — owner approval required]** Copy updated monitoring configs, re-render Alertmanager from `.env`, and
   recreate the monitoring stack:
   ```bash
   scp deploy/server/monitoring/prometheus.yml \
       deploy/server/monitoring/blackbox.yml \
       deploy/server/monitoring/rules.yml \
       HetznerVS:/opt/video-studio/monitoring/
   ssh HetznerVS 'cd /opt/video-studio/monitoring && \
     sudo ./render-alertmanager.sh && \
     docker compose -f compose.monitoring.yaml up -d --force-recreate prometheus blackbox-exporter alertmanager'
   ```
2. **[WRITE — owner approval required]** Deploy the Cloudflare Uptime Worker (after confirming `wrangler deploy --dry-run`
   succeeded in preflight and `TARGET_URL = "https://studio.aividio.com/ready"`,
   `ALERT_FROM = "Video Studio Uptime <studio@aividio.com>"`):
   ```bash
   cd deploy/uptime-worker && wrangler deploy
   ```
3. **[WRITE — owner approval required]** Update external webhooks and clients:
   - **Stripe** (when billing is active): update webhook endpoint to `https://studio.aividio.com/v1/billing/webhook`
     (Stripe does **not** follow `301` redirects on webhook `POST`s).
   - **Fish Audio WhatsApp Voice Agent**: re-run
     `uv run video-studio fish-agent setup --studio-url https://studio.aividio.com --studio-api-key "$VS_API_KEY"`.
   - **CLI / TUI / Mac app**: re-login with `video-studio login --url https://studio.aividio.com`.
   - **API `POST` clients**: notify consumers to update `VS_API_URL` before retiring `studio.medicalrxlab.com`.

---

## 6. Phase 4 — Post-Cutover Verification Checklist (Read-Only)

All checks in this phase are **read-only**:

```bash
# 1. Primary API readiness & version
curl -fsS https://studio.aividio.com/ready | jq .
# Expect: {"status":"ok","database":"ok","redis":"ok","storage":"ok","config":"ok"}

# 2. Primary dashboard logged-out redirect (must be 307 -> https://studio.aividio.com/login)
curl -sI https://studio.aividio.com/ | grep -iE '^(http/|location:)'

# 3. Public llms.txt advertises new origin
curl -fsS https://studio.aividio.com/llms.txt | head -n 6
# Expect: "Base URL: https://studio.aividio.com"

# 4. OpenAPI schema lists https://studio.aividio.com
curl -fsS https://studio.aividio.com/openapi.json | jq '.servers'

# 5. Legacy host returns 301 preserving path and query string on BOTH HTTPS (443) and HTTP (80)
curl -sI "https://studio.medicalrxlab.com/ready?check=1" | grep -iE '^(http/|location:)'
# Expect: HTTP/2 301  and  location: https://studio.aividio.com/ready?check=1

curl -sI "http://studio.medicalrxlab.com/login" | grep -iE '^(http/|location:)'
# Expect: HTTP/1.1 301  and  location: https://studio.aividio.com/login

# 6. TLS certificate covers both SANs and validates cleanly on port 443
openssl s_client -connect studio.aividio.com:443 -servername studio.aividio.com </dev/null 2>/dev/null \
  | openssl x509 -noout -subject -dates -ext subjectAltName
openssl s_client -connect studio.medicalrxlab.com:443 -servername studio.medicalrxlab.com </dev/null 2>/dev/null \
  | openssl x509 -noout -subject -dates -ext subjectAltName

# 7. External uptime Worker status
curl -fsS https://video-studio-uptime.connorodea.workers.dev/status | jq .
```

Also inspect Prometheus via SSH tunnel (`ssh -L 9090:localhost:9090 HetznerVS` -> `http://localhost:9090/alerts`):
only `Watchdog` should be firing, and all `blackbox` + `blackbox-redirect` targets for `studio.aividio.com` must be `UP`.

---

## 7. Phase 5 — Explicit Rollback Procedures (DNS, Nginx, TLS, App/Monitoring)

> **[WRITE — owner approval required]** Every rollback step below modifies live state. Execute only on owner
> authorization (or pre-authorized change-ticket abort criteria).

Because `studio.medicalrxlab.com` DNS was **never deleted** and `/root/domain-cutover-backup` captured Nginx, TLS,
`.env`, and monitoring before Phase 2, rollback restores prior live behavior within ~30 seconds.

### 7.1 Nginx Rollback

1. **[WRITE — owner approval required]** Restore the backed-up Nginx site config and snippets, validate, and reload:
   ```bash
   ssh HetznerVS 'sudo cp -a /root/domain-cutover-backup/nginx-video-studio.bak /etc/nginx/sites-available/video-studio && \
     sudo nginx -t && sudo systemctl reload nginx'
   ```

### 7.2 TLS / Certbot Rollback

If `nginx -t` fails after restoring `nginx-video-studio.bak` because the prior certificate path under
`/etc/letsencrypt/live/studio.medicalrxlab.com/` was altered or removed:

1. **[WRITE — owner approval required]** Restore `/etc/letsencrypt` from `/root/domain-cutover-backup/letsencrypt.bak`,
   confirm the certificate with `certbot certificates`, and reload Nginx:
   ```bash
   ssh HetznerVS 'sudo cp -a /root/domain-cutover-backup/letsencrypt.bak/. /etc/letsencrypt/ && \
     sudo certbot certificates && \
     sudo nginx -t && sudo systemctl reload nginx'
   ```

### 7.3 DNS Rollback

1. Verify `studio.medicalrxlab.com` still points to `167.233.172.188` (read-only: `dig @1.1.1.1 +short A studio.medicalrxlab.com`).
2. **[WRITE — owner approval required]** If `studio.aividio.com` must be taken out of service while troubleshooting,
   remove or pause the `A studio -> 167.233.172.188` record in GoDaddy / Cloudflare DNS (TTL `300` clears within 5
   minutes). Leave `studio.medicalrxlab.com` untouched so live traffic resumes on the legacy host immediately.

### 7.4 Application `.env`, Monitoring, and Uptime Worker Rollback

1. **[WRITE — owner approval required]** Restore `/opt/video-studio/.env`, recreate `api`, `worker`, `web`, and restore
   `/opt/video-studio/monitoring`:
   ```bash
   ssh HetznerVS 'sudo cp -a /root/domain-cutover-backup/.env.bak /opt/video-studio/.env && \
     sudo chmod 600 /opt/video-studio/.env && \
     cd /opt/video-studio && VS_IMAGE_TAG=$(cat CURRENT_TAG) docker compose -f compose.prod.yaml up -d api worker web && \
     sudo cp -a /root/domain-cutover-backup/monitoring.bak/{prometheus.yml,blackbox.yml,rules.yml} /opt/video-studio/monitoring/ && \
     cd /opt/video-studio/monitoring && sudo ./render-alertmanager.sh && \
     docker compose -f compose.monitoring.yaml up -d --force-recreate prometheus blackbox-exporter alertmanager'
   ```
2. **[WRITE — owner approval required]** If the Cloudflare Uptime Worker was already deployed to `studio.aividio.com`,
   roll back via `wrangler rollback` (or revert `deploy/uptime-worker/wrangler.toml` and re-run `wrangler deploy`) so
   the uptime monitor checks `https://studio.medicalrxlab.com/ready` again.

### 7.5 All-in-One Fast VPS Rollback (Nginx + TLS + `.env` + Monitoring)

1. **[WRITE — owner approval required]** Run the full VPS rollback sequence:
   ```bash
   ssh HetznerVS 'sudo cp -a /root/domain-cutover-backup/letsencrypt.bak/. /etc/letsencrypt/ && \
     sudo cp -a /root/domain-cutover-backup/nginx-video-studio.bak /etc/nginx/sites-available/video-studio && \
     sudo nginx -t && sudo systemctl reload nginx && \
     sudo cp -a /root/domain-cutover-backup/.env.bak /opt/video-studio/.env && \
     sudo chmod 600 /opt/video-studio/.env && \
     cd /opt/video-studio && VS_IMAGE_TAG=$(cat CURRENT_TAG) docker compose -f compose.prod.yaml up -d api worker web && \
     sudo cp -a /root/domain-cutover-backup/monitoring.bak/{prometheus.yml,blackbox.yml,rules.yml} /opt/video-studio/monitoring/ && \
     cd /opt/video-studio/monitoring && sudo ./render-alertmanager.sh && \
     docker compose -f compose.monitoring.yaml up -d --force-recreate prometheus blackbox-exporter alertmanager'
   ```

---

## 8. Phase 6 — Retiring `studio.medicalrxlab.com` (After 30–90 Day Soak Window)

Keep the `studio.medicalrxlab.com` 301 redirect and DNS record active for at least **30–90 days**. Before retiring it:

1. Inspect Nginx access logs for remaining traffic to the legacy host (read-only):
   ```bash
   ssh HetznerVS 'grep -c "studio.medicalrxlab.com" /var/log/nginx/video-studio.access.log || true'
   ```
2. **[WRITE — owner approval required]** Once residual traffic is zero (or bots only), remove the legacy `server` block
   from `/etc/nginx/sites-available/video-studio`, reissue the certificate with `-d studio.aividio.com` only, reload
   Nginx (`sudo nginx -t && sudo systemctl reload nginx`), and delete the `studio.medicalrxlab.com` DNS record.
