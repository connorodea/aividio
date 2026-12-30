# Roadmap

## Phase 1 — Single account, single niche, single offer (week 1)

Goal: prove the funnel end-to-end on ONE faceless page before scaling.

- [ ] Pick niche + 1 affiliate offer
- [ ] Buy 1 residential proxy session (scrape.do already configured)
- [ ] Provision 1 fresh IG account
- [ ] Run `warm/` (Selenium-Wire) days 1–7 against it before any instagrapi login
- [ ] `discovery/`: rank top 20 viral posts from niche sources via `ig-scraper-api`
- [ ] `remix/`: download + caption rewrite (claude) + voiceover (elevenlabs/openai TTS) + watermark crop
- [ ] `poster/`: instagrapi session, 3 posts/day, randomized interval
- [ ] `bio_router/`: one Next.js page, `/r/{slug}` → 302 → affiliate URL, click logged
- [ ] `dm_engine/`: comment trigger word → DM affiliate link
- [ ] Measure: follows/day, click-through rate, conversions

## Phase 2 — Multi-account orchestration (week 2–3)

- [ ] Postgres-backed account registry + niche assignments
- [ ] Docker compose: 1 container per account per role (poster, dm_engine)
- [ ] Per-account proxy session pinning (sticky scrape.do session IDs)
- [ ] Quarantine logic: if IG checkpoint detected, pause account, alert
- [ ] Cross-account dedupe (don't post the same source to 2 accounts in same niche within 7 days)
- [ ] Bio router supports per-account themes + offer rotation

## Phase 3 — Scale + intelligence (week 4+)

- [ ] tiktok-intel feeds discovery (cross-platform viral signal)
- [ ] reelwire feeds original-video lane for niches where reposting is too risky
- [ ] Niche-level analytics: which sources, captions, posting times convert
- [ ] Auto-offer-rotation based on conversion data
- [ ] Account warming bot (early-life activity to reduce ban rate on fresh accounts)

## Out of scope (for now)

- Engagement bots (likes/follows/comments by us) — high ban risk, low ROI, save for phase 4
- Carousel / multi-image posts — text overlay reels convert better for affiliate
- Stories — phase 2, after feed posting is stable
- IG Live, Shop, Threads — not faceless-friendly
