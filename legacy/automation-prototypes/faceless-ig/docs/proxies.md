# Proxies & scraping — scrape.do

All IG-bound traffic (read + write) routes through scrape.do residential pool.

## Token

Stored in `~/.zshrc` as `$SCRAPE_DO_API_TOKEN`. Never inline in code or commits. The shared `sd_client` package reads it via `sd_client._token.token()`.

## The five entry points

scrape.do exposes the same residential network through five different surfaces. Each one fits a different role in our pipeline. The `sd_client` package wraps all five with one consistent token-reading layer.

| # | Entry point | sd_client module | We use it in | Why |
|---|---|---|---|---|
| 1 | **HTTP API** | `sd_client.api` | `discovery/`, `remix/` (downloads) | One-shot reads. Simple GET, returns response. |
| 2 | **Proxy mode** (HTTP CONNECT) | `sd_client.proxy` | `poster/` (instagrapi), `dm_engine/` | Long-lived authenticated TCP sessions. instagrapi `.set_proxy(url)` just works. |
| 3 | **playWithBrowser** | `sd_client.browser` | `discovery/` deep scrapes | Server-side headless browser w/ click/wait/execute actions. Cheaper than running our own. |
| 4 | **scrapy-scrapedo** | `sd_client.scrapy_runner` | `discovery/` bulk crawls | Concurrency + retries + dedupe for 1k–100k URL crawls. |
| 5 | **Selenium-Wire** | `sd_client.selenium_wire` | `warm/` (account warming) | Real Chrome on our machine, looks like a person. Highest realism, slowest. |

(Bonus: `sd_client.playwright_async` — async Playwright Python through scrape.do proxy. Reserve for last-resort DM fallback after IG breaks the libraries.)

## Sticky sessions — the rule

Every IG account gets a unique `proxy_session_id` in `accounts.yml`. **All** scrape.do traffic for that account — across all five entry points, across discovery / warm / poster / dm_engine — passes the same session id. Result: scrape.do pins the same residential IP for ~10 min per id, so the account looks like one user on one home network.

Mixing session ids across an account's roles = ban. Don't.

## Per-role defaults

| Role | Entry point | `super_proxy` | `geo_code` | `render` |
|---|---|---|---|---|
| Discovery (single read) | API | false | from niche | false |
| Discovery (bulk crawl) | Scrapy | false | from niche | false |
| Discovery (DOM-heavy page) | playWithBrowser | true | from niche | true |
| Account warming | Selenium-Wire | **true** | account's region | false |
| Posting | Proxy mode | **true** | account's region | false |
| DM sending | Proxy mode | **true** | account's region | false |
| DM fallback | Playwright | **true** | account's region | false |
| Media downloads | API | false | from niche | false |

`super_proxy=true` is mandatory for any path that touches an authenticated IG session (warming, posting, DM). Premium "super" pool is ~3× the cost of the regular pool but the IP reputation is dramatically cleaner.

## Cost discipline

- 1 sticky session id holds for ~10 min. Burn through your work inside that window instead of cycling ids.
- `discovery/` should hit `ig-scraper-api`'s Redis cache for repeats (you save the proxy hit entirely).
- Don't proxy `bio_router/` traffic — that's our own infra, not IG-bound.
- `super_proxy=true` costs more — only flip it on for the roles that need it (table above).

## Fallback chain when scrape.do is degraded

1. **Pause posting + DM**. Direct connections from your home IP = burned account.
2. **Discovery** falls back to `ig-scraper-api`'s cache only (no fresh fetches).
3. **Warming** pauses.
4. **bio_router** keeps running (own infra, not impacted).
5. Resume once scrape.do status page is green.
