"""Guard for URLs that come from third-party APIs (provider download links) before the worker fetches them.

The worker shares a network with Postgres and Redis, so a provider response pointing at an internal address must
never be followed: only https URLs whose host resolves exclusively to public addresses are allowed.
"""

import ipaddress
import socket
from urllib.parse import urlsplit

from video_studio.providers.base import ProviderError

# Indirection so tests can fake DNS for provider hosts without patching socket.getaddrinfo process-wide.
_resolve = socket.getaddrinfo


def require_public_https(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise ProviderError(f"refusing non-https download URL from provider: {parts.scheme or '?'}://...",
                            retryable=False)
    try:
        infos = _resolve(parts.hostname, parts.port or 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise ProviderError(f"cannot resolve download host {parts.hostname}", retryable=True) from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise ProviderError(f"refusing download from non-public address {ip} ({parts.hostname})",
                                retryable=False)
