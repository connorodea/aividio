# Operator runbook

## Daily

- Check `posts` table: any account with 0 posts in last 24h? → investigate
- Check `accounts.last_checkpoint_at`: any new checkpoints? → quarantine + manual login
- Check `clicks` table: which offers / accounts are converting?
- Top up scrape.do credits if low

## Per-account lifecycle

1. **Provision** — create IG account manually on a phone with the same residential IP it'll later use (via scrape.do tunnel or matching ISP). Don't bot-create.
2. **Warm** — 5–7 days. Manual or low-velocity bot: follow 10–20 accounts in niche, like ~30 posts/day, view stories. No posts yet.
3. **Activate** — set `enabled: true` in `accounts.yml`, run `poster` against it.
4. **Quarantine** — on IG checkpoint, pause poster, wait 24h, do manual login via mobile app with proxy, resume.

## Adding a new account

```bash
# 1. Pick a unique proxy session id
# 2. Add to config/accounts.yml
# 3. Persist instagrapi session
python -m poster login --account NEW_USERNAME
# walks through interactive login, saves sessions/<username>.json
# 4. Flip enabled: true
```

## Adding a new niche

```bash
# 1. Add to config/niches.yml with source_accounts + offers
# 2. Seed discovery
python -m discovery scan --niche NEW_NICHE --limit 100
# 3. Confirm candidates table populates
# 4. Assign one or more accounts to that niche
```

## Emergencies

### IG checkpoint (account locked)

1. `UPDATE accounts SET enabled = false WHERE username = '...'`
2. Login to IG mobile app from the proxy IP (use scrape.do tunnel)
3. Solve the checkpoint (usually email/SMS)
4. Re-export sessionid, save to `sessions/<username>.json`
5. Wait 24h before re-enabling

### Bio router down

- 302s fail → clicks lost → revenue lost.
- Set up health check + auto-restart in deploy/.
- Backup: configure Linktree as fallback bio link manually per account.

### scrape.do degraded

- Pause all posters: `python -m poster pause-all`
- Read-only ops still work via ig-scraper-api cache
- Resume after recovery: `python -m poster resume-all`
