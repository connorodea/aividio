"""Jev Ultrafast browser-agent integration.

Wraps Connor's `jev-ultrafast` package (TypeSafe Jev × Browser Harness) behind a
thin, lazy adapter so the rest of aividio never imports the heavy browser stack
unless a browser task actually runs.

Jev picks an operation (CLICK / TYPE_TEXT / SELECT / SCROLL_UP / SCROLL_DOWN /
WAIT / DONE / BLOCKED) and a target element in ONE request per decision cycle:
no screenshots in the default loop, no code generation, no site-specific scripts.

Useful for browser flows that lack a clean public API (account setup, dashboard
verification, trend research). Note: it does not yet handle file uploads, so it
cannot post a video file by itself.

Requires ``TYPESAFE_API_KEY``. ``TEXT_MODEL_API_KEY`` (defaults to DeepSeek) is
only needed for TYPE_TEXT form fills.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Iterator


class BrowserAgentError(RuntimeError):
    """Raised when the Jev browser agent cannot run (missing key / dep / browser)."""


@dataclass
class BrowserStep:
    """One decision/action cycle emitted by the agent."""

    elapsed_ms: int
    status: str
    action: str | None = None
    choice: str | None = None
    confidence: float | None = None


def _require_env() -> None:
    if not os.environ.get("TYPESAFE_API_KEY"):
        raise BrowserAgentError(
            "TYPESAFE_API_KEY is not set. Add it to .env — TypeSafe's Jev model "
            "drives the browser agent."
        )


def run_browser_task(
    url: str,
    goal: str,
    *,
    screenshots: bool = False,
) -> Iterator[BrowserStep]:
    """Run one Jev browser task from ``url`` toward ``goal``.

    Yields a :class:`BrowserStep` after every cycle and stops when the agent
    reports ``done`` or ``blocked``. Lazy-imports ``jev_ultrafast`` so the heavy
    browser dependency is only required when a task is actually run.

    Raises:
        BrowserAgentError: If ``TYPESAFE_API_KEY`` is missing or the
            ``jev-ultrafast`` package is not installed.
    """
    try:
        from jev_ultrafast import Agent
    except ImportError as exc:
        raise BrowserAgentError(
            "jev-ultrafast is not installed. Install it with:\n"
            "  uv add 'jev-ultrafast @ git+https://github.com/connorodea/jev-ultrafast.git'"
        ) from exc

    _require_env()

    with Agent(url, goal, screenshots=screenshots) as agent:
        for state in agent.run():
            history = state.get("history") or []
            last = history[-1] if history else {}
            yield BrowserStep(
                elapsed_ms=int(state.get("elapsed_ms") or 0),
                status=state.get("status") or "unknown",
                action=last.get("action"),
                choice=last.get("choice"),
                confidence=last.get("confidence"),
            )
