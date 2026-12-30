"""Proxy mode.

Builds proxy URLs in scrape.do's `http://<TOKEN>:<options>@proxy.scrape.do:8080` shape
for tools that natively speak HTTP proxies:

    - instagrapi / aiograpi   (.set_proxy)
    - instagram_private_api   (proxy arg)
    - requests / httpx        (HTTP_PROXY env or transport)
    - any subprocess that honors HTTP_PROXY

Options are encoded in the password segment as `key=value&key=value`.
"""

from __future__ import annotations

import os
from typing import Iterable
from urllib.parse import quote

from sd_client._token import token

PROXY_HOST = "proxy.scrape.do"
PROXY_PORT = 8080


def _opts(parts: Iterable[str]) -> str:
    return "&".join(p for p in parts if p)


def proxy_url_for(
    *,
    session_id: str | None = None,
    super_proxy: bool = False,
    geo_code: str | None = None,
    render: bool = False,
) -> str:
    """
    Build a scrape.do proxy URL.

    Args:
      session_id   sticky session id (10-min IP pinning per id)
      super_proxy  use the premium "super" residential pool — recommended for IG logins
      geo_code     ISO 3166-1 alpha-2 (e.g. "us", "gb")
      render       enable headless JS render server-side (slower, costs more)

    Returns:
      "http://<TOKEN>:<OPTIONS>@proxy.scrape.do:8080"
    """
    opts: list[str] = []
    if render:
        opts.append("render=true")
    else:
        opts.append("render=false")
    if super_proxy:
        opts.append("super=true")
    if session_id:
        opts.append(f"session={session_id}")
    if geo_code:
        opts.append(f"geoCode={geo_code}")

    user = quote(token(), safe="")
    pwd = quote(_opts(opts), safe="")
    return f"http://{user}:{pwd}@{PROXY_HOST}:{PROXY_PORT}"


def apply_to_instagrapi(client, *, session_id: str, super_proxy: bool = True, geo_code: str = "us") -> None:
    """Set the scrape.do sticky proxy on an instagrapi/aiograpi Client."""
    url = proxy_url_for(session_id=session_id, super_proxy=super_proxy, geo_code=geo_code)
    client.set_proxy(url)


def env_for(*, session_id: str, super_proxy: bool = False, geo_code: str | None = None) -> dict[str, str]:
    """Return env vars to inject into a subprocess so it routes through scrape.do."""
    url = proxy_url_for(session_id=session_id, super_proxy=super_proxy, geo_code=geo_code)
    return {
        "HTTP_PROXY": url,
        "HTTPS_PROXY": url,
        "http_proxy": url,
        "https_proxy": url,
        # the IGs sometimes hit cdninstagram.com — don't bypass those either
        "NO_PROXY": "",
        "no_proxy": "",
    }


def is_proxy_configured() -> bool:
    try:
        token()
        return True
    except RuntimeError:
        return False
