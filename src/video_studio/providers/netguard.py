"""Guard for URLs that come from third-party APIs (provider download links) before the worker fetches them.

The worker shares a network with Postgres and Redis, so a provider response pointing at an internal address must
never be followed: only https URLs whose host resolves exclusively to public addresses are allowed.
"""

import ipaddress
import logging
import socket
from urllib.parse import urlsplit

from video_studio.providers.base import ProviderError

log = logging.getLogger(__name__)

# Indirection so tests can fake DNS for provider hosts without patching socket.getaddrinfo process-wide.
_resolve = socket.getaddrinfo
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_IPV4_COMPATIBLE = ipaddress.ip_network("::/96")


def _embedded_ipv4_is_global(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """NAT64 (64:ff9b::/96) and IPv4-compatible (::/96) addresses count as global but carry an IPv4 target, which a
    NAT64 gateway would reach: 64:ff9b::7f00:1 is 127.0.0.1."""
    if ip.version == 4 or not (ip in _NAT64 or ip in _IPV4_COMPATIBLE):
        return True
    return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF).is_global


def public_addresses(host: str, port: int) -> list[str]:
    """Every address `host` resolves to, refusing the host when any of them is not public.

    Callers that connect themselves should connect to one of these addresses, not resolve the name again: a second
    lookup can return a different (internal) answer, which is how DNS rebinding gets past a check."""
    try:
        infos = _resolve(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        log.info("cannot resolve host %s: %s", host, exc)
        raise ProviderError("cannot resolve host", retryable=True) from exc
    addresses: list[str] = []
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global or not _embedded_ipv4_is_global(ip):
            # The message reaches API callers too (a host they typed), so the host and address stay in the log.
            log.info("refusing non-public address %s for host %s", ip, host)
            raise ProviderError("refusing non-public address", retryable=False)
        if str(ip) not in addresses:
            addresses.append(str(ip))
    if not addresses:
        log.info("cannot resolve host %s: no addresses", host)
        raise ProviderError("cannot resolve host", retryable=True)
    return addresses


def https_destination(url: str) -> tuple[str, int]:
    """Validate the URL and return the host and port whose addresses must be checked."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise ProviderError("invalid URL", retryable=False) from exc
    if parts.scheme != "https" or not parts.hostname:
        raise ProviderError("refusing non-https download URL", retryable=False)
    if parts.username or parts.password:
        raise ProviderError("refusing URL with embedded credentials", retryable=False)
    return parts.hostname, port or 443


def require_public_https(url: str) -> None:
    public_addresses(*https_destination(url))
