# Production server

| Item | Value |
|---|---|
| Host | `ssh HetznerVS` (alias `HetznerFF`), 167.233.172.188 |
| Plan | Hetzner CAX21 (4 ARM vCPU, 8 GB, 80 GB), nbg1, HetznerLR hcloud account |
| URL | https://studio.aividio.com (Cloudflare DNS, not proxied; legacy https://studio.medicalrxlab.com 301-redirects here) |
| Apex domain (optional web/marketing) | https://aividio.com, www.aividio.com. See `docs/DOMAIN_CUTOVER_PREFLIGHT.md` (read-only) and `docs/DOMAIN_CUTOVER_LIVE.md` (owner-gated) for DNS, TLS, and cutover steps. |
| App dir | `/opt/video-studio`: `compose.prod.yaml`, `vs-deploy.sh`, `.env` (mode 600), `CURRENT_TAG` |

## How updates reach the server

Follow [Release controls](../../docs/RELEASES.md) to verify the release assets. Publishing leaves the server unchanged.
Preview the deployment and get owner approval before making server changes. Build both linux/arm64 images
(`video-studio-api` and `video-studio-web`) from the verified source commit. Load them and install the reviewed
Compose file and scripts through the approved deployment plan. Keep the source and registry credentials off the server.

For a new version, `vs-deploy.sh X.Y.Z` checks the image IDs and Compose services. It requires a verified backup
before changing an existing version. It runs forward migrations, starts the application services and checks
`/ready`, `/login`, the root redirect and the workers. The default health check timeout is 180 seconds.

After a failed health check, automatic recovery requires the previous schema, retained Compose file and matching
image IDs. For manual recovery, use `vs-deploy.sh --rollback X.Y.Z` with a retained version compatible with the
live schema. This skips migrations. If the schema changed, preserve the live database and restore the verified
backup to a separate database for review before a switch.

## Bootstrap (done 2026-10-22)

1. `hcloud server create --name video-studio --type cax21 --location nbg1 --image ubuntu-24.04` (HetznerLR context).
2. Docker CE + compose plugin, nginx, certbot, ufw (OpenSSH + Nginx Full), fail2ban, 4 GB swap, SSH password
   login off.
3. `/opt/video-studio/.env` from `.env.example` plus `POSTGRES_PASSWORD`, `VS_PUBLIC_BASE_URL`; never in git.
4. `deploy/server/nginx-video-studio.conf` → `/etc/nginx/sites-available/video-studio` (`__DOMAIN__` set to
   `studio.aividio.com`, with the legacy `studio.medicalrxlab.com` 301 redirect block intact and
   `/etc/nginx/snippets/vs-security.conf` installed from `deploy/server/nginx/vs-security.conf`), then
   `certbot --nginx --cert-name studio.aividio.com -d studio.aividio.com -d studio.medicalrxlab.com`. Add
   `-d aividio.com -d www.aividio.com` if the apex/www hosts are served from this box (see
   `docs/DOMAIN_CUTOVER_PREFLIGHT.md` and `docs/DOMAIN_CUTOVER_LIVE.md`, and run `scripts/domain_cutover_preflight.sh`).

## Operations

- Logs: `cd /opt/video-studio && VS_IMAGE_TAG=$(cat CURRENT_TAG) docker compose -f compose.prod.yaml logs -f api worker`
- Redeploy a loaded tag: `/opt/video-studio/vs-deploy.sh <X.Y.Z>`
- Each release adds about 1.5 GB of images; old tags are kept (nothing is deleted automatically).

## Effects pack

`/opt/video-studio/effects` holds the FilmFusion effects pack; compose mounts it read-only into the worker as
`/effects` (`VS_EFFECTS_DIR`). Update it from the release Mac with `scripts/sync_effects.sh` (`--dry-run` first);
it copies assets, then the manifest, and deletes nothing. Restart the worker after the first sync. An empty
directory only turns effects off. Details: `docs/EFFECTS.md`.

## Monitoring and alerts

| Layer | What | Where |
|---|---|---|
| Outside uptime | Cloudflare Worker `video-studio-uptime` checks `/ready` every 5 min; emails on down (2 failed runs) and on recovery | `deploy/uptime-worker`, status at https://video-studio-uptime.connorodea.workers.dev/status |
| Metrics + alerts | Prometheus (30 d), Alertmanager (email via Resend from studio@aividio.com), node-exporter, blackbox probes of `/ready` and `/login` + TLS expiry | `/opt/video-studio/monitoring` (`deploy/server/monitoring`), UI at `ssh -L 9090:localhost:9090 HetznerVS` |
| Container health | `vs-container-metrics.timer` writes running/healthy/restart counts every minute (cAdvisor cannot read Docker 29) | node-exporter textfile collector |
| App errors | Sentry project `video-studio` (Upscaled Distribution LLC org); bodies, cookies, auth headers and API keys are scrubbed | `VS_SENTRY_DSN` in `.env` |

Alert rules: `deploy/server/monitoring/rules.yml` (host disk/memory/CPU, containers, endpoints, TLS, scrape targets,
backups) plus the app rules in `deploy/prometheus/alerts.yml`. Validate before deploying:
`docker run --rm -v $PWD/deploy:/w --entrypoint promtool prom/prometheus:v2.53.0 check rules /w/server/monitoring/rules.yml`.
After editing `.env` alert settings, run `monitoring/render-alertmanager.sh` and restart alertmanager.

## Backups

- `vs-backup.timer` (03:30 UTC): `pg_dump -Fc` to `/var/backups/video-studio/`, then restores it into a throwaway
  Postgres and checks row counts before marking success (`vs_backup_last_success_timestamp_seconds`; `BackupStale`
  alerts after 30 h). Nothing is pruned automatically.
- Hetzner daily server backups (7 kept) cover the whole disk, including rendered media.

### Restore a backup for review

Set `dump` to the full path of the verified backup and run these commands from `/opt/video-studio` in Bash. Use a fresh database for
each review. The command chain stops if the review database already exists.

```bash
export VS_IMAGE_TAG="$(cat CURRENT_TAG)"
pg=(docker compose -f "compose.prod.$VS_IMAGE_TAG.yaml" exec -T postgres)
"${pg[@]}" createdb -U video video_studio_restore &&
  "${pg[@]}" pg_restore -U video -d video_studio_restore --exit-on-error --single-transaction --no-owner < "$dump" &&
  "${pg[@]}" psql -U video -d video_studio_restore -c 'SELECT version_num FROM alembic_version'
```

Check the restored revision,
tenant and job counts, and recent records. Keep the live database serving while you reconcile writes since the
dump. Agree on the cutover with the owner after verification.

## Hardening

ufw (SSH + HTTPS only), SSH keys only, fail2ban, unattended security upgrades, nginx security headers
(`nginx/vs-security.conf`) and a per-IP API rate limit (`nginx/vs-ratelimit.conf`) in front of the per-key limiter,
TLS via certbot with automatic renewal, all app ports bound to 127.0.0.1, secrets only in `/opt/video-studio/.env` (600).

## Request logging and tracing

Every request is logged twice with one shared id: nginx writes a JSON line to
`/var/log/nginx/video-studio.access.log` (`nginx/vs-logging.conf`: request id, status, bytes, latency, upstream time;
rotated by logrotate, 14 days) and forwards `X-Request-ID` to the API, whose JSON logs (`docker logs
video-studio-api-1`) carry the same `request_id`, plus tenant and job ids where known. A client-supplied
`X-Request-ID` is kept, so a caller can trace its own calls: `grep <id> /var/log/nginx/video-studio.access.log`.

## Host hardening (files in `deploy/server/host`, applied 2026-10-23)

| File | Installed at | Purpose |
|---|---|---|
| `10-hardening.conf` | `/etc/ssh/sshd_config.d/` | keys only, no X11/agent forwarding, MaxAuthTries 3 |
| `60-hardening.sysctl` | `/etc/sysctl.d/60-hardening.conf` | no ICMP redirects, log martians |
| `jail.local` | `/etc/fail2ban/jail.d/video-studio.local` | sshd, nginx-botsearch, nginx-limit-req jails |
| `52video-studio-upgrades` | `/etc/apt/apt.conf.d/52video-studio` | patch Docker too; auto-reboot 04:30 UTC (after the backup) |
| `daemon.json` | `/etc/docker/daemon.json` | live-restore, no-new-privileges, log limits |
| `vs-reboot-metric.sh` | `/opt/video-studio/` | `vs_reboot_required` metric, `RebootPending` alert |

nginx: `nginx/vs-default-server.conf` (sites-enabled/00-default) drops requests for the bare IP or unknown hosts;
`X-Forwarded-For` is overwritten with the real client address; 429s carry the security headers.

Monitoring runs on its own Docker network (`video-studio-monitoring`) shared only with the API; `/metrics`
requires `VS_METRICS_TOKEN`. Alertmanager posts an always-firing `Watchdog` alert to the uptime Worker's
`/heartbeat` every 5 minutes; the Worker emails if those heartbeats stop for 15 minutes (dead-man's switch).

### Notes from the second audit (2026-10-23)

- ufw applies `/etc/ufw/sysctl.conf` after systemd-sysctl and sets `log_martians=0`; the `60-hardening` values
  are therefore also set there (`net/ipv4/conf/{all,default}/log_martians=1`).
- Debian's fail2ban default backend is `systemd`, which ignores `logpath`; the nginx jails set `backend = auto`
  and nginx writes a combined-format `access.log` (media tokens masked) for `nginx-botsearch`.
- The web container's healthcheck and the deploy gate request `/`, which runs the auth proxy; `/login` is
  prerendered and would hide a proxy failure (this is how the 0.3.0 redirect 500 slipped through).
