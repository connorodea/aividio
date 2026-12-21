"""Single source of truth for SCRAPE_DO_API_TOKEN."""

from __future__ import annotations

import os


def token() -> str:
    val = (
        os.environ.get("SCRAPE_DO_API_TOKEN")
        or os.environ.get("SCRAPEDO_API_TOKEN")
        or os.environ.get("SCRAPE_DO_API_KEY")
        or ""
    )
    if not val:
        raise RuntimeError(
            "scrape.do token not found. Expected SCRAPE_DO_API_TOKEN "
            "(set in ~/.zshrc or project .env)."
        )
    return val
