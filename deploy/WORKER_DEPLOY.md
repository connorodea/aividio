# Deploying the worker + scheduler (W4)

Prod runs only `aividio-api` and `aividio-web` today, so nothing posts on a
cadence. This adds a single process that runs the **job worker** (executes
queued jobs — generation, clipping, upload) **and** the **scheduler** (enqueues
jobs when a channel's cadence is due).

`vidmation worker --with-scheduler` runs both in one process.

## ⚠️ Production change — run these yourself (needs a dry run + your approval)

This touches the live Hetzner box (`aividio.com`). Per production-safety rules
it was **not** executed from the build session. Review, then run on the server:

```bash
# on the Hetzner box (ssh hetznerCO), as the deploy/root user
sudo cp /var/www/aividio/deploy/aividio-worker.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now aividio-worker
sudo systemctl status aividio-worker --no-pager
journalctl -u aividio-worker -f        # watch it pick up jobs
```

Rollback:

```bash
sudo systemctl disable --now aividio-worker
sudo rm /etc/systemd/system/aividio-worker.service
sudo systemctl daemon-reload
```

## Before enabling

1. **YouTube auth per channel** — each channel needs an OAuth token (browser
   consent). Without it, uploads now **fail loudly** (they used to silently
   report success). Authorize via the channel's connect flow or
   `vidmation youtube setup`.
2. **Cadence** lives in the channel profile (`youtube.schedule`) and/or the DB
   `Schedule` table. Confirm the intended per-channel cadence before enabling,
   or the scheduler will start enqueuing immediately.
3. Upload-only jobs always use private visibility. Set `youtube.visibility`
   to private on new channel profiles to preview generated videos privately.
