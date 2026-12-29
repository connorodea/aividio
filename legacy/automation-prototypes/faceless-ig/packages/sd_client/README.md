# sd_client

Shared scrape.do client used by every other package. Exposes **all five** scrape.do entry points behind one consistent surface so callers don't have to remember which one to use for which job.

## The matrix

| Entry point | Module | Best for | Cost |
|---|---|---|---|
| **HTTP API** | `sd_client.api` | Quick one-shot reads, simple GETs | $ |
| **Proxy mode** | `sd_client.proxy` | Long-lived authenticated sessions (instagrapi) | $ |
| **playWithBrowser** | `sd_client.browser` | Pages requiring click/wait/JS interaction, served by their JS-render farm | $$ |
| **Scrapy integration** | `sd_client.scrapy_runner` | Bulk crawls (1k–100k URLs) with concurrency, retries, dedupe | $ |
| **Selenium-Wire** | `sd_client.selenium_wire` | **Account warming** — real Chrome, human-like behavior | $$$ |

The rules of thumb:

- If `ig-scraper-api` can answer it → use `ig-scraper-api` (it already proxies through scrape.do server-side, you save 1 hop)
- Else if it's a single read → **API mode**
- Else if it's an authenticated long-lived session → **Proxy mode**
- Else if the data requires DOM interaction (click "see more", scroll, expand carousel) → **playWithBrowser**
- Else if it's a large crawl → **Scrapy mode**
- For account warming (first 5–7 days of a new IG account) → **Selenium-Wire** with a real Chrome profile

## Why we need 5

Each IG-facing task has a different detectability profile. instagrapi posting from a residential IP through scrape.do = looks like the IG app. Selenium-Wire driving Chrome through scrape.do = looks like a person in a browser. They have *different* fingerprints, so IG's risk model treats them as different "personalities". That's a feature — our posting account and our "engagement warming" can look like two different people even though they share the same sticky IP.

## Common environment

All entry points read:

- `SCRAPE_DO_API_TOKEN` (from `~/.zshrc` → fall back to project `.env`)
- Per-call: `session_id`, `geo_code`, `super`, `render`

## Examples

```python
from sd_client.api import APIClient
from sd_client.proxy import proxy_url_for
from sd_client.browser import PlayAction, fetch_with_actions

# API mode
api = APIClient()
html = api.get("https://www.instagram.com/some_user/", session="acc1", render=False).text

# Proxy mode — handed to instagrapi
url = proxy_url_for(session_id="acc1", super_proxy=True, geo_code="us")
client.set_proxy(url)   # instagrapi/aiograpi

# playWithBrowser — render + click + extract
html = fetch_with_actions(
    "https://www.instagram.com/reel/XYZ/",
    actions=[
        PlayAction.wait(2000),
        PlayAction.click("article div[role=button]"),
        PlayAction.wait(1000),
        PlayAction.execute("document.documentElement.outerHTML"),
    ],
    session="acc1",
    geo_code="us",
)
```
