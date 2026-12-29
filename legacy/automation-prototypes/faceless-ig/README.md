# faceless-ig

Orchestration layer for running multiple faceless Instagram pages and routing engagement to affiliate offers.

## What this is (and isn't)

This repo is the **glue** — it does not re-implement scraping, content gen, or video tooling. It composes existing packages:

| Subsystem | Lives in | Repo |
|---|---|---|
| Public IG data + viral discovery | `ig-scraper-api` (external) | `connorodea/ig-scraper-api` |
| Original image content gen | `facelessig` (external) | `connorodea/facelessig` |
| Faceless video gen | `reelwire` / `aividio` (external) | `connorodea/reelwire`, `connorodea/aividio` |
| **Shared scrape.do client** (API / proxy / playWithBrowser / scrapy / selenium / playwright) | `packages/sd_client/` (this repo) | new |
| **Multi-account poster** | `packages/poster/` (this repo) | new |
| **Comment → DM affiliate funnel** | `packages/dm_engine/` (this repo) | new |
| **Discovery → ranking → queue** | `packages/discovery/` (this repo) | new |
| **Account warming (Selenium-Wire)** | `packages/warm/` (this repo) | new |
| **Light remix (caption/crop/voiceover)** | `packages/remix/` (this repo) | new |
| **Bio-link router + click attribution** | `packages/bio_router/` (this repo, Next.js) | new |

External repos are NOT vendored — they're consumed as installed Python packages or via HTTP/MCP.

## Strategic lanes (see `docs/lanes.md`)

1. **Repost / remix** — `ig-scraper-api` finds viral source → `remix` → `poster` → engagement
2. **Original** — `facelessig` / `reelwire` → `poster` → engagement
3. **Hybrid** — discovery informs niche; content is original

All lanes share: `poster` + `dm_engine` + `bio_router`.

## Proxy egress: scrape.do

Every IG-facing HTTP/login call routes through scrape.do residential pool, keyed by `$SCRAPE_DO_API_TOKEN` (already in `~/.zshrc`). One sticky session per account; account ↔ session-id mapping lives in `config/accounts.yml`. See `docs/proxies.md`.

## Setup

```bash
cd ~/developer/faceless-ig
cp .env.example .env                 # then fill credentials
docker compose up -d                 # postgres + redis (shared state)
cp config/accounts.example.yml config/accounts.yml
cp config/niches.example.yml config/niches.yml
# edit the yml files to define your accounts + niches

# install shared client first, then leaf packages
pip install -e packages/sd_client
pip install -e packages/discovery -e packages/poster -e packages/dm_engine -e packages/remix
# warm uses Selenium-Wire — opt in:
pip install -e 'packages/sd_client[selenium]' -e packages/warm
# discovery bulk crawls — opt in:
pip install -e 'packages/discovery[bulk]'
```

## Day-to-day commands

```bash
# Discover viral content in a niche (writes to queue table)
python -m discovery scan --niche stoicism --limit 50

# Warm a fresh account for day N (Selenium-Wire, real Chrome via scrape.do)
python -m warm run --account stoicfuel --day 1

# Run the poster for one account (foreground, for testing)
python -m poster run --account stoicfuel

# Run the DM engine (listens for comments, sends DMs)
python -m dm_engine run --account stoicfuel

# Start the bio router locally
cd packages/bio_router && pnpm dev
```

Production orchestration = one process per account per role (poster, dm_engine), supervised via systemd or docker compose. See `docs/runbook.md`.

## Status

Skeleton only — packages are stubs. See `ROADMAP.md`.
