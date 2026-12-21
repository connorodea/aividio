"""scrapy-scrapedo wrapper — for bulk crawls.

Optional. Requires `pip install -e 'packages/sd_client[scrapy]'`.

Use when discovery needs to crawl 1k–100k URLs (e.g. enumerating all posts of
50 source accounts). Scrapy handles concurrency, retries, dedupe, and pipelines.
"""

from __future__ import annotations

from typing import Any

from sd_client._token import token

try:
    from scrapydo import scrapedo  # type: ignore
except ImportError:  # pragma: no cover
    scrapedo = None  # type: ignore[assignment]


def build_request_parameters(
    *,
    geo_code: str | None = None,
    super_proxy: bool = False,
    render: bool = False,
    play_with_browser: list[dict[str, Any]] | None = None,
) -> Any:
    """Build a scrapydo.RequestParameters for use in a Spider's __init__."""
    if scrapedo is None:
        raise RuntimeError(
            "scrapy-scrapedo not installed. "
            "Install with: pip install -e 'packages/sd_client[scrapy]'"
        )
    params: dict[str, Any] = {}
    if geo_code:
        params["geoCode"] = geo_code
    params["super"] = super_proxy
    params["render"] = render
    if play_with_browser:
        params["playWithBrowser"] = play_with_browser
    return scrapedo.RequestParameters(token=token(), params=params)
