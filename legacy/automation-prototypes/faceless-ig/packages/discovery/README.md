# discovery

Finds viral content in a niche by querying `ig-scraper-api`, scores it, and pushes top candidates into the `candidates` table for `remix/` or for human curation.

## CLI

```bash
discovery scan --niche stoicism --limit 50
discovery scan --niche ai_productivity --source-account aiwithpaul
discovery rank --niche stoicism --top 20
```

## Inputs

- `config/niches.yml` — source accounts + hashtags per niche
- `$IG_SCRAPER_API_URL` — your own scraper (local uvicorn or RapidAPI)
- `$DATABASE_URL` — postgres for the `candidates` table

## Scoring (v0)

```
score = log10(view_count + 1) * 0.5
      + (engagement_rate * 100) * 0.3
      + recency_decay(posted_at) * 0.2
      - already_posted_penalty
```

`already_posted_penalty` = 1000 if this exact source has been posted by ANY of our accounts in the last 7 days (cross-account dedupe).

Tune the weights per niche later. Start dumb.
