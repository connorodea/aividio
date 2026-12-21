# bio_router

Next.js app served at `bio.<your-domain>`. Each account's IG bio link points here. Logs every click for per-account attribution before redirecting to the affiliate URL.

## URL shape

```
https://bio.example.com/{slug}                 # per-account landing page
https://bio.example.com/r/{slug}?a={account}&p={post}&u={username}   # redirect, logs click
```

- `slug` ↔ account, defined in `config/accounts.yml` as `bio_router_slug`
- `a`, `p`, `u` are attribution params — DM links include them; bio button links include `a` only

## Pages

| Path | Renders |
|---|---|
| `/{slug}` | Niche-themed landing with offer button(s) + secondary social proof |
| `/r/{slug}` | Logs click in `clicks` table → 302 to offer URL (weighted choice from `niches.yml`) |
| `/api/click` | (internal) atomic click logger |

## Deploy

To `hetznerCO` as `bio.upscaledist.com` (or your own domain). Same patterns as `lockrooms-motion` / `aiwholesail` deploys. Reverse-proxied via nginx.

## Why not Linktree

- Per-account click attribution (Linktree only does aggregate)
- Free server-side A/B of offers per niche
- Comment-to-DM coupon codes map back to the same click table
- One less SaaS dependency
- A future "premium-feeling" bio page increases CTR vs the generic Linktree UI

## Status

Stub — `package.json` will land in phase 1 when we actually deploy.
