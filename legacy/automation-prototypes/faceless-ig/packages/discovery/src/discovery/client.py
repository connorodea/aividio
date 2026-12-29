"""Thin client around ig-scraper-api.

Supports two modes:
  - Local dev: hits http://localhost:8000 with X-RapidAPI-Proxy-Secret
  - Prod: hits https://instagram-scraper-api.p.rapidapi.com with X-RapidAPI-Key

The choice is driven entirely by IG_SCRAPER_API_URL / RAPIDAPI_KEY in env.
"""

from __future__ import annotations

from typing import Any

import httpx
import structlog

from discovery.settings import settings

log = structlog.get_logger()


class IGScraperClient:
    def __init__(
        self,
        base_url: str | None = None,
        proxy_secret: str | None = None,
        rapidapi_key: str | None = None,
        tier: str = "PRO",
        timeout: float = 10.0,
    ) -> None:
        self.base_url = (base_url or settings.ig_scraper_api_url).rstrip("/")
        self.proxy_secret = proxy_secret or settings.ig_scraper_api_proxy_secret
        self.rapidapi_key = rapidapi_key or settings.rapidapi_key
        self.tier = tier
        self._http = httpx.Client(timeout=timeout)

    def _headers(self) -> dict[str, str]:
        # If a RapidAPI key is set, assume we're going through the gateway.
        if self.rapidapi_key:
            return {
                "X-RapidAPI-Key": self.rapidapi_key,
                "X-RapidAPI-Host": "instagram-scraper-api.p.rapidapi.com",
            }
        # Local/direct: simulate what the RapidAPI gateway adds.
        return {
            "X-RapidAPI-Proxy-Secret": self.proxy_secret,
            "X-RapidAPI-Subscription": self.tier,
            "X-RapidAPI-User": "faceless-ig-discovery",
        }

    def user(self, username: str) -> dict[str, Any]:
        r = self._http.get(
            f"{self.base_url}/v1/user",
            params={"username": username},
            headers=self._headers(),
        )
        r.raise_for_status()
        return r.json()

    def user_posts(self, username: str, limit: int = 12) -> dict[str, Any]:
        r = self._http.get(
            f"{self.base_url}/v1/user_posts",
            params={"username": username, "limit": limit},
            headers=self._headers(),
        )
        r.raise_for_status()
        return r.json()

    def post(self, shortcode: str) -> dict[str, Any]:
        r = self._http.get(
            f"{self.base_url}/v1/post",
            params={"shortcode": shortcode},
            headers=self._headers(),
        )
        r.raise_for_status()
        return r.json()

    def close(self) -> None:
        self._http.close()
