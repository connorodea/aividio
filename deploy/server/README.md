# Production server

| Item | Value |
|---|---|
| Host | `ssh HetznerVS` (alias `HetznerFF`), 167.233.172.188 |
| Plan | Hetzner CAX21 (4 ARM vCPU, 8 GB, 80 GB), nbg1, HetznerLR hcloud account |
| URL | https://studio.medicalrxlab.com (Cloudflare DNS, not proxied) |
| App dir | `/opt/video-studio`: `compose.prod.yaml`, `vs-deploy.sh`, `.env` (mode 600), `CURRENT_TAG` |

## How updates reach the server

`scripts/release.sh <X.Y.Z>` on the release Mac builds `video-studio-api` and `video-studio-web` for
linux/arm64, streams them over SSH into `docker load`, and runs `vs-deploy.sh <X.Y.Z>`, which:

1. runs `alembic upgrade head`,
2. switches api, worker and web to the new tag,
3. waits up to 180 s for `/ready` and the dashboard login page,
4. rolls back to the previous tag if either check fails.

The server holds no source code and no GitHub or registry credentials. Migrations are forward only: a rollback
keeps the newer schema, so every migration must stay backward compatible with the previous release.

## Bootstrap (done 2026-10-22)

1. `hcloud server create --name video-studio --type cax21 --location nbg1 --image ubuntu-24.04` (HetznerLR context).
2. Docker CE + compose plugin, nginx, certbot, ufw (OpenSSH + Nginx Full), fail2ban, 4 GB swap, SSH password
   login off.
3. `/opt/video-studio/.env` from `.env.example` plus `POSTGRES_PASSWORD`, `VS_PUBLIC_BASE_URL`; never in git.
4. `deploy/server/nginx-video-studio.conf` → `/etc/nginx/sites-available/video-studio` (domain filled in), then
   `certbot --nginx -d studio.medicalrxlab.com`.

## Operations

- Logs: `cd /opt/video-studio && VS_IMAGE_TAG=$(cat CURRENT_TAG) docker compose -f compose.prod.yaml logs -f api worker`
- Redeploy a loaded tag: `/opt/video-studio/vs-deploy.sh <X.Y.Z>`
- Each release adds about 1.5 GB of images; old tags are kept (nothing is deleted automatically).
