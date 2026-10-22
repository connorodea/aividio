# video-studio-uptime

External uptime monitor for `https://studio.medicalrxlab.com`, running on Cloudflare Workers.
Because it runs on Cloudflare's edge (not our server), it detects a full server outage.

Checks `TARGET_URL` every 5 minutes via cron trigger. A run is "failed" when the HTTP status is
not 200, the JSON `status` field is not `"ok"`, or the request times out (10s timeout, one retry
after 20s). The site is declared **down** after 2 consecutive failed runs (~10 min) and a
**recovery** email is sent when it comes back up (with downtime duration). Emails are sent via
Resend; secrets are never stored in files.

## One-time setup

1. Create the KV namespace and put its id in `wrangler.toml`:

   ```
   wrangler kv namespace create STATE
   ```

   Copy the printed `id` into `wrangler.toml` (replace `__KV_ID__` under `[[kv_namespaces]]`).

2. Store the Resend API key as a Worker secret:

   ```
   wrangler secret put RESEND_API_KEY
   ```

   (Paste the key when prompted. Never commit it.)

3. Verify `[vars]` in `wrangler.toml` matches your alert addresses (`ALERT_TO` is comma-separated).

## Deploy

```
wrangler deploy
```

## Logs

```
wrangler tail
```

## Testing

- Check current state from the deployed worker (`https://video-studio-uptime.<your-subdomain>.workers.dev/status`):

  ```
  curl https://video-studio-uptime.<your-subdomain>.workers.dev/status
  ```

  First response after deploy: `{"state":"unknown","since":null,"failures":0}` until the first cron run.

- Trigger a real failure: temporarily change `TARGET_URL` in `wrangler.toml` to a path that 404s
  (e.g. `https://studio.medicalrxlab.com/ready-broken`), `wrangler deploy`, and wait ~10 minutes
  (two failed cron runs) to receive the DOWN email. Revert and deploy again to test the
  RECOVERED email (which includes downtime duration).

- Manual cron invocation for faster testing: `wrangler dev --test-scheduled`, then in another
  terminal: `curl "http://localhost:8787/__scheduled?cron=*/5+*+*+*+*"`.
