"""Async Playwright + scrape.do proxy.

Optional. Requires `pip install -e 'packages/sd_client[playwright]'` and
`playwright install chromium` once.

Use case: DM engine fallback when both instagrapi and instagram_private_api
fail on a particular endpoint (rare but happens after IG patches). A real
Chromium driven by Playwright can usually still do it.

Also useful for one-off scraping of pages where the playWithBrowser action
language isn't expressive enough.
"""

from __future__ import annotations

from typing import Any, AsyncIterator
from contextlib import asynccontextmanager

from sd_client._token import token


def build_proxy(*, session_id: str | None = None, super_proxy: bool = True, geo_code: str = "us") -> dict[str, str]:
    """Return a Playwright proxy dict for browser.launch(proxy=...)."""
    opts = ["render=false"]
    if super_proxy:
        opts.append("super=true")
    if session_id:
        opts.append(f"session={session_id}")
    if geo_code:
        opts.append(f"geoCode={geo_code}")

    return {
        "server": "http://proxy.scrape.do:8080",
        "username": token(),
        "password": "&".join(opts),
    }


@asynccontextmanager
async def browser_context(
    *,
    session_id: str | None = None,
    super_proxy: bool = True,
    geo_code: str = "us",
    headless: bool = True,
    storage_state: str | None = None,
) -> AsyncIterator[Any]:
    """Yield a Playwright BrowserContext routed through scrape.do.

    Usage:
        async with browser_context(session_id="acc1") as ctx:
            page = await ctx.new_page()
            await page.goto("https://www.instagram.com/...")
            ...
    """
    from playwright.async_api import async_playwright  # noqa: WPS433 (lazy import)

    proxy = build_proxy(session_id=session_id, super_proxy=super_proxy, geo_code=geo_code)
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=headless,
            proxy=proxy,
            args=["--ignore-certificate-errors", "--disable-blink-features=AutomationControlled"],
        )
        ctx = await browser.new_context(
            viewport={"width": 414, "height": 896},
            user_agent=(
                "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) "
                "Version/17.4 Mobile/15E148 Safari/604.1"
            ),
            storage_state=storage_state,
        )
        try:
            yield ctx
        finally:
            await ctx.close()
            await browser.close()
