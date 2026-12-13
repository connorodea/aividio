"""The common interface for publishing a finished video to a platform other than YouTube (UPS-683).

A publisher takes a video file and a title and returns the platform's own id for the post; ``status`` then reports
whether the platform finished processing it. Adapters are built with a short-lived access token that the caller
opened from tenant-scoped storage (``platform_connections``). An adapter never reads the database itself and never
logs or returns the token.

``PublishError`` has the same fields as ``youtube.PublishError``: ``kind``, ``retryable`` and ``outcome_unknown``.
``outcome_unknown`` means the platform may already hold the post, so a retry could create a duplicate.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

# Platforms with an adapter. A tenant can only store a credential for one of these.
PLATFORMS = frozenset({"tiktok", "instagram", "x", "linkedin"})
PLATFORM_LABELS = {
    "youtube": "YouTube",
    "tiktok": "TikTok",
    "instagram": "Instagram",
    "x": "X",
    "linkedin": "LinkedIn",
}

_TOKEN = re.compile(r"[\x21-\x7e]{1,4096}")


def is_plausible_token(token: str) -> bool:
    """A bearer token is printable ASCII without spaces. Anything else would become a malformed request header."""
    return isinstance(token, str) and _TOKEN.fullmatch(token) is not None


class PublishError(Exception):
    """A publish step that failed. ``kind`` is one of ``missing_file``, ``auth``, ``rate_limited``, ``network``,
    ``rejected``, ``bad_response`` or ``unsupported_platform``."""

    def __init__(self, message: str, retryable: bool = False, kind: str = "rejected", outcome_unknown: bool = False):
        super().__init__(message)
        self.retryable = retryable
        self.kind = kind
        self.outcome_unknown = outcome_unknown


@dataclass(frozen=True)
class PublishStatus:
    """``state`` is ``processing``, ``published`` or ``failed``; ``reason`` is a short platform code for a failure.
    ``post_id`` and ``post_url`` are the platform's own identifiers for a published post, when it reports them."""

    state: str
    reason: str | None = None
    post_id: str | None = None
    post_url: str | None = None


@runtime_checkable
class Publisher(Protocol):
    platform: str

    def publish(
        self, video_path: Path, *, title: str, privacy: str, on_progress: Callable[[float], None] | None = None
    ) -> str:
        """Upload ``video_path`` and return the platform's id for the post."""
        ...

    def status(self, publish_id: str) -> PublishStatus:
        """Where the platform has got to with a post returned by ``publish``."""
        ...

    def close(self) -> None:
        """Release the adapter's HTTP connections. Safe to call more than once."""
        ...


def publisher_for(platform: str, access_token: str, **kwargs) -> Publisher:
    if platform == "tiktok":
        from video_studio.tiktok import TikTokPublisher

        return TikTokPublisher(access_token, **kwargs)
    if platform == "instagram":
        from video_studio.instagram import InstagramPublisher

        return InstagramPublisher(access_token, **kwargs)
    if platform == "x":
        from video_studio.x_publisher import XPublisher

        return XPublisher(access_token, **kwargs)
    if platform == "linkedin":
        from video_studio.linkedin import LinkedInPublisher

        return LinkedInPublisher(access_token, **kwargs)
    raise PublishError(f"unsupported publishing platform {platform!r}", kind="unsupported_platform")
