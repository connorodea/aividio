"""Per-job USD budget and primary/secondary fallback shared by the paid AI media providers (Replicate, fal)."""

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from video_studio.providers.base import MediaProvider, MediaResult, ProviderError


class CostBudget:
    """Running USD budget for paid media requests (Replicate, fal); charges are checked before any request is sent."""

    def __init__(self, max_usd: float) -> None:
        self._max_usd = max_usd
        self._spent_usd = 0.0

    @property
    def spent_usd(self) -> float:
        return self._spent_usd

    def can_afford(self, usd: float) -> bool:
        return self._spent_usd + usd <= self._max_usd

    def charge(self, usd: float, what: str) -> None:
        if self._spent_usd + usd > self._max_usd:
            raise ProviderError(
                f"cost budget exceeded for {what}: would spend {self._spent_usd + usd:.6f} USD"
                f" of {self._max_usd:.6f} USD",
                retryable=False,
            )
        self._spent_usd += usd


class FallbackMediaProvider:
    """Tries the primary provider, then the secondary one with identical arguments."""

    def __init__(self, primary: Any, secondary: Any) -> None:
        self._primary = primary
        self._secondary = secondary
        self.name = f"{primary.name}+{secondary.name}"

    def fetch(self, query: str, index: int, out_dir: Path, width: int, height: int) -> MediaResult:
        return self.fetch_with(lambda provider: provider.fetch(query, index, out_dir, width, height))

    def fetch_with(self, request: Callable[[MediaProvider], MediaResult]) -> MediaResult:
        """Try each provider with its own request, preserving the configured fallback order."""

        def attempt(provider):
            return provider.fetch_with(request) if isinstance(provider, FallbackMediaProvider) else request(provider)

        try:
            return attempt(self._primary)
        except ProviderError as exc:
            logging.getLogger(__name__).warning(
                "primary provider %s failed (%s); falling back to %s",
                self._primary.name,
                exc,
                self._secondary.name,
            )
            return attempt(self._secondary)
