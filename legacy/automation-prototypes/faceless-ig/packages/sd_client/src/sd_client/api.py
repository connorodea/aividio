"""HTTP API mode.

Calls scrape.do directly:
    https://api.scrape.do/?token=...&url=<encoded>&session=...&geoCode=us&super=true&render=true

Best for one-shot reads where you don't need a long-lived authenticated session.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

import httpx
import structlog

from sd_client._token import token

log = structlog.get_logger()

API_BASE = "https://api.scrape.do"


class APIClient:
    def __init__(self, timeout: float = 30.0) -> None:
        self._http = httpx.Client(timeout=timeout)
        self._token = token()

    def _params(
        self,
        url: str,
        *,
        session: str | None = None,
        geo_code: str | None = None,
        super_proxy: bool = False,
        render: bool = False,
        custom_headers: dict[str, str] | None = None,
        play_with_browser: list[dict[str, Any]] | None = None,
        forward_headers: bool = False,
    ) -> dict[str, str]:
        params: dict[str, str] = {
            "token": self._token,
            "url": url,
        }
        if session:
            params["session"] = session
        if geo_code:
            params["geoCode"] = geo_code
        if super_proxy:
            params["super"] = "true"
        if render:
            params["render"] = "true"
        if play_with_browser:
            params["playWithBrowser"] = quote(json.dumps(play_with_browser), safe="")
        if forward_headers:
            params["forwardHeaders"] = "true"
        if custom_headers:
            for k, v in custom_headers.items():
                params[f"customHeaders[{k}]"] = v
        return params

    def get(
        self,
        url: str,
        *,
        session: str | None = None,
        geo_code: str | None = None,
        super_proxy: bool = False,
        render: bool = False,
        custom_headers: dict[str, str] | None = None,
        play_with_browser: list[dict[str, Any]] | None = None,
    ) -> httpx.Response:
        params = self._params(
            url,
            session=session,
            geo_code=geo_code,
            super_proxy=super_proxy,
            render=render,
            custom_headers=custom_headers,
            play_with_browser=play_with_browser,
        )
        log.debug("sd_client.api.get", url=url, session=session, render=render, super=super_proxy)
        r = self._http.get(API_BASE, params=params)
        return r

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "APIClient":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()
