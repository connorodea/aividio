"""Selenium-Wire integration — for account warming.

Optional. Requires `pip install -e 'packages/sd_client[selenium]'`.

Why Selenium-Wire vs instagrapi:
  - First 5-7 days of a new IG account are the highest-risk for ban.
  - instagrapi looks like the official mobile app from one IP.
  - Selenium-Wire driving a real Chrome with a real cookie profile looks
    like a human, which is exactly what warming needs.

After warming, you switch the account over to instagrapi for posting.
The same scrape.do session id should be reused so the IP stays sticky.
"""

from __future__ import annotations

from typing import Any

from sd_client._token import token


def build_options(
    *,
    session_id: str,
    super_proxy: bool = True,
    geo_code: str = "us",
    render: bool = False,
    verify_ssl: bool = False,
) -> dict[str, Any]:
    """Build the dict to pass as `seleniumwire_options=` to webdriver.Chrome."""
    opts = ["render=" + ("true" if render else "false")]
    if super_proxy:
        opts.append("super=true")
    opts.append(f"session={session_id}")
    if geo_code:
        opts.append(f"geoCode={geo_code}")

    pwd = "&".join(opts)
    formatted_proxy = f"http://{token()}:{pwd}@proxy.scrape.do:8080"

    return {
        "proxy": {
            "http": formatted_proxy,
            "https": formatted_proxy,
            "verify_ssl": verify_ssl,
        },
    }


def chrome_args(headless: bool = False, user_data_dir: str | None = None) -> list[str]:
    """Recommended Chrome args for IG warming."""
    args = [
        "--ignore-certificate-errors",
        "--no-sandbox",
        "--disable-blink-features=AutomationControlled",
        "--disable-dev-shm-usage",
        "--window-size=414,896",  # iPhone XR portrait — IG looks "right" at this size
    ]
    if headless:
        args.append("--headless=new")
    if user_data_dir:
        args.append(f"--user-data-dir={user_data_dir}")
    return args
