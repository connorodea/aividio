"""Selenium-Wire driver factory bound to a faceless-ig account."""

from __future__ import annotations

import os
from pathlib import Path

from sd_client.selenium_wire import build_options, chrome_args


CHROME_PROFILE_ROOT = Path(os.path.expanduser("~/.faceless-ig/chrome-profiles"))


def chrome_for_account(
    account: str,
    *,
    session_id: str,
    geo_code: str = "us",
    headless: bool = False,
):
    """Construct a configured selenium-wire Chrome WebDriver for an account.

    Importing selenium-wire is lazy because it's an optional dependency.
    """
    from seleniumwire import webdriver  # type: ignore
    from selenium.webdriver.chrome.options import Options  # type: ignore

    profile_dir = CHROME_PROFILE_ROOT / account
    profile_dir.mkdir(parents=True, exist_ok=True)

    chrome_options = Options()
    for arg in chrome_args(headless=headless, user_data_dir=str(profile_dir)):
        chrome_options.add_argument(arg)

    sw_options = build_options(
        session_id=session_id,
        super_proxy=True,
        geo_code=geo_code,
        render=False,
    )

    driver = webdriver.Chrome(options=chrome_options, seleniumwire_options=sw_options)
    return driver
