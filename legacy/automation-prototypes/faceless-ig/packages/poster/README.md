# poster

Multi-account Instagram poster. One process per account. Reads the `candidates` queue (filled by `discovery/` + optionally `remix/`), posts reels/photos, logs to `posts` table.

## Built on

- [`instagrapi`](https://github.com/subzeroid/instagrapi) — modern unofficial Python client
- scrape.do sticky-session proxy per account
- Postgres for queue + history

## CLI

```bash
poster login --account stoicfuel       # one-time interactive, persists sessions/<username>.json
poster run --account stoicfuel         # foreground loop (for dev)
poster post --account stoicfuel --candidate-id 1234   # post a specific candidate now
poster pause --account stoicfuel
poster resume --account stoicfuel
poster pause-all
poster resume-all
```

## Behavior

- Loads `config/accounts.yml`, finds account, resolves niche, applies schedule.
- At each scheduled window:
  1. Pulls top-scored unposted candidate for the account's niche.
  2. Runs through `remix/` if `lane: remix` (downloads + modifies the source).
  3. Calls `clip_upload()` (reel) or `photo_upload()` based on content type.
  4. Inserts a row into `posts` with timestamp, shortcode, candidate_id.
  5. Marks the candidate as posted for this account.
- All HTTP for this account goes through scrape.do with the account's `proxy_session_id`.

## Ban mitigations

- Sleep jitter (60–180s) before each major API call
- Randomized posting time within the window
- Caption rewrite (per `remix/`) — no two accounts post identical text
- One IG action per minute max per account
- Detect checkpoint → set `accounts.last_checkpoint_at`, raise alert, exit
