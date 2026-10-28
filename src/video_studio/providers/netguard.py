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


def public_addresses(host: str, port: int) -> list[str]:
    """Every address `host` resolves to, refusing the host when any of them is not public.

    Callers that connect themselves should connect to one of these addresses, not resolve the name again: a second
    lookup can return a different (internal) answer, which is how DNS rebinding gets past a check."""
    try:
        infos = _resolve(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise ProviderError(f"cannot resolve host {host}", retryable=True) from exc
    addresses: list[str] = []
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise ProviderError(f"refusing non-public address {ip} ({host})", retryable=False)
        if str(ip) not in addresses:
            addresses.append(str(ip))
    if not addresses:
        raise ProviderError(f"cannot resolve host {host}", retryable=True)
    return addresses


def require_public_https(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise ProviderError(
            f"refusing non-https download URL from provider: {parts.scheme or '?'}://...", retryable=False
        )
    public_addresses(parts.hostname, parts.port or 443)
