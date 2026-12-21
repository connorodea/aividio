# Architecture

```
                      ┌───────────────────────────────────────────────┐
                      │                  scrape.do                    │
                      │   residential pool — accessed via 5 surfaces  │
                      │   (API / Proxy / playWithBrowser / Scrapy /   │
                      │    Selenium-Wire) all unified by sd_client    │
                      └───────────────────────────────────────────────┘
                              ▲           ▲           ▲
                              │ reads     │ warming   │ authed posts/DMs
                              │ (API)     │ (Sel-Wire)│ (Proxy mode)
                              │           │           │
┌─────────────────────────────┴─────┐    ┌────────────┴───────────────┐
│       DISCOVERY (read path)        │    │     ENGAGEMENT (write path) │
│                                    │    │                             │
│  ┌──────────────────────────────┐  │    │  ┌───────────────────────┐ │
│  │ packages/discovery           │  │    │  │ packages/poster        │ │
│  │  - HTTP client → ig-scraper- │  │    │  │  - instagrapi          │ │
│  │    api (your prod RapidAPI)  │  │    │  │  - 1 session / account │ │
│  │  - or local app/scrapers/*   │  │    │  │  - sticky proxy        │ │
│  │  - ranks viral candidates    │  │    │  │  - reads queue         │ │
│  └──────────────┬───────────────┘  │    │  └──────────┬─────────────┘ │
│                 │                  │    │             │               │
│                 ▼                  │    │             ▼               │
│       ┌──────────────────┐         │    │  ┌───────────────────────┐ │
│       │ packages/remix   │         │    │  │ packages/dm_engine     │ │
│       │  - download      │         │    │  │  - instagram_private_  │ │
│       │  - caption rewrite (LLM) │  │    │  │    api (fallback DM)  │ │
│       │  - crop, voiceover (TTS) │  │    │  │  - comment listener   │ │
│       │  - dedupe vs facelessig  │  │    │  │  - DM affiliate link  │ │
│       └──────────┬───────┘         │    │  └──────────┬─────────────┘ │
└──────────────────┼─────────────────┘    └─────────────┼───────────────┘
                   │                                    │
                   ▼                                    ▼
       ┌────────────────────────────────────────────────────┐
       │              Postgres (shared state)                │
       │   - accounts, niches, sources                        │
       │   - candidates (discovered, scored, queued, posted)  │
       │   - posts (per-account post log)                     │
       │   - dms (sent, opened, clicked)                      │
       │   - clicks (bio-router attribution)                  │
       └─────────────────────────┬──────────────────────────┘
                                 │
                                 ▼
            ┌───────────────────────────────────────────┐
            │           packages/bio_router              │
            │  - Next.js per-account bio page            │
            │  - /go/{slug}?a={account} → 302 → offer    │
            │  - logs click → attribution per account    │
            └────────────────┬──────────────────────────┘
                             │
                             ▼
                  ┌──────────────────────┐
                  │  Affiliate networks   │
                  │  (Amazon, ShareASale, │
                  │   ClickBank, Impact)  │
                  └──────────────────────┘
```

## Why five scrape.do entry points (not one)

Each IG-facing job has a different detectability profile. A fresh account browsing in Chrome (Selenium-Wire) looks like a human; an instagrapi post (Proxy mode) looks like the mobile app; a discovery scan (API mode) looks like a public web visitor. Even when they share the same residential IP via sticky sessions, the *fingerprints* differ — and that's the point. IG's risk model treats them as distinct "personalities" doing different things, instead of one bot doing everything from one box.

`sd_client` wraps all five behind one config and one token. See `docs/proxies.md` for the per-role decision matrix.

## Why two posting libraries

- `instagrapi` (primary, in `poster/`) — modern + maintained. Owns: feed posts, reels, stories.
- `instagram_private_api` (fallback, in `dm_engine/`) — older, lower-level. Owns: comments → DM, follow/unfollow, signature granularity.

When one is broken by an IG update, the other usually still works for *its* role.

## Why your own ig-scraper-api owns discovery

- It's already production-grade with residential egress, caching, and rate limiting.
- It runs **logged-out** — discovery never burns an account's authed session.
- Local dev can hit a local `uvicorn` instance; prod can hit the deployed RapidAPI URL.

## Why a bio router (not Linktree)

- Per-account click attribution → know which page converts.
- Server-side redirect logs → no JS, fast, no dependency.
- Trivial A/B for offer rotation per niche.
- Eventually: comment-to-DM coupon codes that map back to the same click table.
