"""Brain cost source (spec 6 Budget): the OpenRouter key's cumulative USD usage. Never returns the key."""

from __future__ import annotations

import json
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

KEY_URL = "https://openrouter.ai/api/v1/key"  # key info only; no completion, no cost


class UsageSource(Protocol):
    def total_usd(self) -> float | None: ...


def _urlopen(url: str, headers: dict) -> bytes:
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=20) as r:
        return r.read()


class OpenRouterUsage:
    def __init__(self, key_file: Path, fetch: Callable[[str, dict], bytes] = _urlopen) -> None:
        self.key_file, self.fetch = Path(key_file), fetch

    def total_usd(self) -> float | None:
        try:
            key = self.key_file.read_text().strip()
            usage = json.loads(self.fetch(KEY_URL, {"Authorization": f"Bearer {key}"}))["data"]["usage"]
            return float(usage)
        except (OSError, ValueError, KeyError, TypeError):
            return None
