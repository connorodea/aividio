"""playWithBrowser actions — remote-JS interaction via scrape.do.

scrape.do runs a real headless browser server-side, applies the actions in
order, and returns the final HTML (or whatever the last Execute returned).

Cheaper than running our own browser, and the egress IP is residential.

Use when:
  - the page requires clicking through a paywall / cookie banner
  - the data lives behind a lazy-loaded React component
  - you need a few seconds of DOM interaction but don't want to spin up Playwright
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sd_client.api import APIClient


@dataclass(frozen=True)
class PlayAction:
    """Builder for a single playWithBrowser action.

    See https://scrape.do/documentation/play-with-browser/ for full reference.
    """

    payload: dict[str, Any]

    @classmethod
    def click(cls, selector: str) -> "PlayAction":
        return cls({"Action": "Click", "Selector": selector})

    @classmethod
    def wait(cls, ms: int) -> "PlayAction":
        return cls({"Action": "Wait", "Timeout": int(ms)})

    @classmethod
    def wait_for(cls, selector: str, timeout_ms: int = 5000) -> "PlayAction":
        return cls({"Action": "WaitSelector", "Selector": selector, "Timeout": timeout_ms})

    @classmethod
    def execute(cls, js: str) -> "PlayAction":
        return cls({"Action": "Execute", "Execute": js})

    @classmethod
    def scroll(cls, x: int = 0, y: int = 1000) -> "PlayAction":
        return cls({"Action": "ScrollTo", "X": x, "Y": y})

    @classmethod
    def type_text(cls, selector: str, text: str) -> "PlayAction":
        return cls({"Action": "WriteText", "Selector": selector, "Text": text})


def fetch_with_actions(
    url: str,
    actions: list[PlayAction],
    *,
    session: str | None = None,
    geo_code: str = "us",
    super_proxy: bool = True,
) -> str:
    """Run a browser session with the given actions, return the final HTML/text."""
    payload = [a.payload for a in actions]
    with APIClient() as api:
        r = api.get(
            url,
            session=session,
            geo_code=geo_code,
            super_proxy=super_proxy,
            render=True,
            play_with_browser=payload,
        )
        r.raise_for_status()
        return r.text
