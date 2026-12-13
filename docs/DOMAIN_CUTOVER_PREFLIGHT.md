# Domain Cutover Preflight (100% Read-Only & Dry-Run)

> **Mode: 100% READ-ONLY / DRY-RUN ONLY.** Every command in this document is read-only or runs an offline/staging
> dry-run with **zero production impact**. No DNS records, TLS certificates, Nginx configs, `.env` files, containers,
> or Cloudflare Workers are modified by this runbook.
>
> Live cutover and rollback steps are isolated in [`docs/DOMAIN_CUTOVER_LIVE.md`](DOMAIN_CUTOVER_LIVE.md) and require
> explicit written owner approval from Connor.

---

## 1. Automated Local Repo Preflight (Offline, Read-Only)

Run the read-only preflight script from the repo root. In default local mode it makes **zero** SSH or network calls and
exits `0` only if every local cutover invariant holds:

```bash
scripts/domain_cutover_preflight.sh
# Machine-readable JSON report:
scripts/domain_cutover_preflight.sh --json
```

What local mode verifies:
1. `scripts/release.sh` defaults `SERVER_URL` to `https://studio.aividio.com` with zero `medicalrxlab` references.
2. `deploy/server/nginx-video-studio.conf` includes `snippets/vs-security.conf`, every included snippet exists locally
   under `deploy/server/nginx/`, the primary block targets `__DOMAIN__` (`studio.aividio.com`), and the **only** active
   `studio.medicalrxlab.com` directive in the repo is inside the explicit legacy 301 redirect `location /` block
   (`return 301 https://studio.aividio.com$request_uri;`).
3. `deploy/uptime-worker/wrangler.toml` probes `TARGET_URL = "https://studio.aividio.com/ready"` and sends alerts from
   `studio@aividio.com` (`aividio.com` Resend-verified domain).
4. `deploy/server/monitoring/blackbox.yml`, `deploy/server/monitoring/prometheus.yml`,
   `deploy/server/monitoring/rules.yml`, `deploy/prometheus/alerts.yml`,
   `deploy/server/monitoring/alertmanager.yml.tmpl`, and `deploy/server/monitoring/render-alertmanager.sh` target
   `studio.aividio.com` (matching the Uptime Worker `/ready` probe), use `smtp.resend.com:587` with
   `VS_ALERT_EMAIL_FROM`, and contain zero `medicalrxlab` targets.
5. `.env.example` and `.env.production.example` align `VS_ALERT_EMAIL_FROM` on `studio@aividio.com` (matching
   `wrangler.toml` `ALERT_FROM` and `deploy/server/README.md`) and contain zero `medicalrxlab` references.
6. Split runbooks (`docs/DOMAIN_CUTOVER.md`, `docs/DOMAIN_CUTOVER_PREFLIGHT.md`, `docs/DOMAIN_CUTOVER_LIVE.md`) are
   present and cleanly separated.

---

## 2. Automated Unit & Config Regression Tests (Offline, Read-Only)

```bash
export VS_GATE_REMOTE=0
uv run pytest -q \
  tests/test_domain_aividio.py \
  tests/test_domain_cutover_preflight.py \
  tests/test_nginx_body_limits.py \
  tests/test_config_production.py \
  tests/test_config_billing_urls.py \
  tests/test_env_example.py
```

---

## 3. Offline Prometheus & Alert Rules Validation (Read-Only Docker Mount)

Requires local Docker; mounts `deploy/` read-only (`:ro`):

```bash
docker run --rm -v "$PWD/deploy:/w:ro" --entrypoint promtool prom/prometheus:v2.53.0 \
  check rules /w/server/monitoring/rules.yml
docker run --rm -v "$PWD/deploy:/w:ro" --entrypoint promtool prom/prometheus:v2.53.0 \
  check rules /w/prometheus/alerts.yml
docker run --rm -v "$PWD/deploy:/w:ro" --entrypoint promtool prom/prometheus:v2.53.0 \
  check config /w/server/monitoring/prometheus.yml
```

---

## 4. Optional Read-Only Host Probe (`--check-host`)

When you have SSH access to `HetznerVS` (`167.233.172.188`) and want to verify host prerequisites **without modifying
any file or service**, run:

```bash
scripts/domain_cutover_preflight.sh --check-host
# Override SSH host alias if needed:
scripts/domain_cutover_preflight.sh --check-host --ssh-host HetznerVS
```

What `--check-host` checks (strictly read-only, `ssh -o BatchMode=yes`):
- `/etc/nginx/snippets/vs-security.conf` exists and is readable (required by `nginx-video-studio.conf` lines 19, 46, 149).
- `/etc/nginx/conf.d/vs-logging.conf`, `/etc/nginx/conf.d/vs-ratelimit.conf`, and `/etc/nginx/sites-enabled/00-default`
  exist on the host.
- `nginx` and `certbot` binaries are installed.
- `/opt/video-studio/.env` and `/opt/video-studio/monitoring/render-alertmanager.sh` exist (file existence only; never
  prints secrets).

To also verify the current live Nginx config syntax without modifying anything:

```bash
ssh HetznerVS 'sudo nginx -t'
```

---

## 5. Read-Only DNS & Resend Email Verification Checks

Inspect current public DNS before authorizing any DNS updates (GoDaddy or Cloudflare):

```bash
dig @1.1.1.1 +short A studio.medicalrxlab.com
dig @1.1.1.1 +short A studio.aividio.com
dig @1.1.1.1 +short A aividio.com
dig @1.1.1.1 +short CNAME www.aividio.com
```

Expected pre-cutover: `studio.medicalrxlab.com` returns `167.233.172.188`.

Inspect Resend email DNS records for `aividio.com` (read-only):

```bash
dig @1.1.1.1 +short TXT resend._domainkey.aividio.com
dig @1.1.1.1 +short TXT send.aividio.com
dig @1.1.1.1 +short MX  send.aividio.com
dig @1.1.1.1 +short TXT _dmarc.aividio.com
```

Confirm in the Resend dashboard (**Domains -> `aividio.com`**) that `aividio.com` shows **Verified** so all three
senders on the domain work without bounces:
- Alertmanager (`VS_ALERT_EMAIL_FROM="Video Studio Alerts <studio@aividio.com>"`)
- Cloudflare Uptime Worker (`ALERT_FROM = "Video Studio Uptime <studio@aividio.com>"` in `deploy/uptime-worker/wrangler.toml`)
- Production Auth Emails (`VS_AUTH_EMAIL_FROM="AIVIDIO <studio@aividio.com>"` or `no-reply@aividio.com` + `VS_RESEND_API_KEY`)

---

## 6. Dry-Run External Tool Checks (Zero Live Deploy)

### 6.1 Cloudflare Uptime Worker Dry-Run

Validates `deploy/uptime-worker/wrangler.toml` and JS bundle without publishing:

```bash
cd deploy/uptime-worker && wrangler deploy --dry-run
```

### 6.2 Let's Encrypt Staging Dry-Run (Only After DNS `A studio.aividio.com -> 167.233.172.188` Propagates)

Tests ACME HTTP-01 validation against the Let's Encrypt **staging** CA without modifying live certs or Nginx:

```bash
ssh HetznerVS 'sudo certbot certonly --staging --dry-run --nginx \
  -d studio.aividio.com -d studio.medicalrxlab.com'
```

---

## 7. Go / No-Go Gate Before Requesting Live Cutover Approval

Confirm every box below is checked before requesting Connor's written go-ahead for
[`docs/DOMAIN_CUTOVER_LIVE.md`](DOMAIN_CUTOVER_LIVE.md):

- [ ] `scripts/domain_cutover_preflight.sh` passes locally with exit code `0`.
- [ ] `scripts/domain_cutover_preflight.sh --check-host` confirms `/etc/nginx/snippets/vs-security.conf` and required
      Nginx/monitoring files exist on `HetznerVS`.
- [ ] All pytest regression tests in Section 2 pass with `VS_GATE_REMOTE=0`.
- [ ] `promtool` checks pass on `rules.yml`, `alerts.yml`, and `prometheus.yml`.
- [ ] `wrangler deploy --dry-run` succeeds and targets `https://studio.aividio.com/ready` with `studio@aividio.com`.
- [ ] Resend shows `aividio.com` as **Verified** (matching `studio@aividio.com` for Alertmanager, Uptime Worker, and
      production auth emails).
- [ ] Connor has explicitly approved the live cutover window and DNS change (GoDaddy / Cloudflare).
