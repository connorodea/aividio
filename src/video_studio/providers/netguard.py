"""Guard for URLs that come from third-party APIs (provider download links) before the worker fetches them.

The worker shares a network with Postgres and Redis, so a provider response pointing at an internal address must
never be followed: only https URLs whose host resolves exclusively to public addresses are allowed.
"""

import io
import ipaddress
import logging
import os
import socket
import tempfile
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from time import monotonic
from urllib.parse import urljoin, urlsplit

import httpx
from PIL import Image, UnidentifiedImageError

from video_studio.providers.base import ProviderError

log = logging.getLogger(__name__)

# Indirection so tests can fake DNS for provider hosts without patching socket.getaddrinfo process-wide.
_resolve = socket.getaddrinfo
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_IPV4_COMPATIBLE = ipaddress.ip_network("::/96")
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
DEFAULT_MAX_REDIRECTS = 5
DEFAULT_MAX_IMAGE_PIXELS = 40_000_000
ALLOWED_IMAGE_FORMATS = frozenset({"PNG", "JPEG", "WEBP"})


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


def verify_image_bytes(
    raw: bytes,
    *,
    allowed_formats: frozenset[str] = ALLOWED_IMAGE_FORMATS,
    max_pixels: int = DEFAULT_MAX_IMAGE_PIXELS,
    label: str = "image",
) -> tuple[str, int, int]:
    """Decode and verify image bytes (format + positive bounded dimensions + full pixel load)."""
    if not raw:
        raise ProviderError(f"{label}: empty image payload", retryable=False)
    try:
        with Image.open(io.BytesIO(raw)) as img:
            fmt = img.format
            if fmt not in allowed_formats:
                raise ProviderError(
                    f"{label}: unsupported image format {fmt!r}; allowed: {', '.join(sorted(allowed_formats))}",
                    retryable=False,
                )
            w, h = img.size
            if w <= 0 or h <= 0 or w * h > max_pixels:
                raise ProviderError(f"{label}: image dimensions ({w}x{h}) exceed allowed limits", retryable=False)
            img.verify()
        with Image.open(io.BytesIO(raw)) as img:
            img.load()
            w, h = img.size
            fmt = img.format or fmt
    except ProviderError:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError) as exc:
        raise ProviderError(f"{label}: invalid or corrupt image payload", retryable=False) from exc
    return str(fmt), int(w), int(h)


def _format_http_error(exc: httpx.HTTPError, redact: Callable[[str], str] | None) -> str:
    msg = str(exc)
    return redact(msg) if redact is not None else msg


def _remaining(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise httpx.TimeoutException("download timed out")
    return remaining


def _open_pinned(http: httpx.Client, logical: httpx.URL, timeout: httpx.Timeout, deadline: float) -> httpx.Response:
    host, port = https_destination(str(logical))
    connect_deadline = min(deadline, monotonic() + timeout.connect) if timeout.connect is not None else deadline
    addresses = public_addresses(host, port)
    for index, ip in enumerate(addresses):
        remaining = _remaining(deadline)
        limits = {
            key: min(value, remaining) if value is not None else remaining for key, value in timeout.as_dict().items()
        }
        # Reserve connect time for the other checked addresses if one route times out.
        limits["connect"] = _remaining(connect_deadline) / (len(addresses) - index)
        request = httpx.Request(
            "GET",
            logical.copy_with(host=ip),
            headers={"Host": logical.netloc, "Connection": "close"},
            extensions={"sni_hostname": host, "timeout": limits},
        )
        try:
            return http.send(request, auth=None, stream=True, follow_redirects=False)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            if index + 1 == len(addresses):
                raise
    raise AssertionError("public_addresses returned no addresses")


def download_public_https_to_file(
    url: str,
    dest: Path,
    *,
    max_bytes: int,
    client: httpx.Client | None = None,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
    timeout: httpx.Timeout | None = None,
    label: str = "download",
    redact: Callable[[str], str] | None = None,
    validator: Callable[[Path], None] | None = None,
) -> Path:
    """Stream `url` directly to a temporary file with per-hop SSRF validation, verify via `validator`,
    and atomically promote to `dest` without buffering the full payload in memory."""
    target = Path(dest)
    if target.is_symlink():
        raise ProviderError(f"{label}: target path must not be a symlink", retryable=False)
    target.parent.mkdir(parents=True, exist_ok=True)
    current = url
    owns_client = client is None
    http = client or httpx.Client(
        timeout=timeout or httpx.Timeout(60.0, connect=10.0),
        trust_env=False,
        limits=httpx.Limits(max_keepalive_connections=0),
    )
    request_timeout = timeout or http.timeout
    # Share the connection budget across addresses and redirects. Once connected, HTTPX bounds
    # network reads separately, so local disk writes do not consume another address's allowance.
    budget = max((value for value in request_timeout.as_dict().values() if value is not None), default=60.0)
    deadline = monotonic() + budget
    try:
        for hop in range(max_redirects + 1):
            try:
                logical = httpx.URL(current)
                with closing(_open_pinned(http, logical, request_timeout, deadline)) as response:
                    _remaining(deadline)
                    if response.status_code in _REDIRECT_STATUSES:
                        location = response.headers.get("location")
                        if not location:
                            raise ProviderError(f"{label}: redirect missing Location header", retryable=False)
                        if hop >= max_redirects:
                            raise ProviderError(
                                f"{label}: exceeded maximum redirects ({max_redirects})", retryable=False
                            )
                        current = urljoin(current, location)
                        continue
                    if response.status_code != 200:
                        retryable = response.status_code == 429 or response.status_code >= 500
                        raise ProviderError(f"{label}: HTTP {response.status_code}", retryable=retryable)
                    declared = response.headers.get("content-length", "")
                    if declared.isascii() and declared.isdecimal() and int(declared) > max_bytes:
                        raise ProviderError(f"{label}: exceeds {max_bytes} bytes", retryable=False)
                    fd, tmp_name = tempfile.mkstemp(
                        prefix=f".{target.stem}-", suffix=target.suffix or ".tmp", dir=target.parent
                    )
                    tmp = Path(tmp_name)
                    try:
                        written = 0
                        with os.fdopen(fd, "wb") as fh:
                            for chunk in response.iter_bytes():
                                if not chunk:
                                    continue
                                written += len(chunk)
                                if written > max_bytes:
                                    raise ProviderError(f"{label}: exceeds {max_bytes} bytes", retryable=False)
                                fh.write(chunk)
                        if written == 0:
                            raise ProviderError(f"{label}: empty download response", retryable=False)
                        if validator is not None:
                            validator(tmp)
                        os.replace(tmp, target)
                        return target
                    finally:
                        tmp.unlink(missing_ok=True)
            except httpx.InvalidURL as exc:
                raise ProviderError(f"{label}: invalid URL", retryable=False) from exc
            except httpx.HTTPError as exc:
                raise ProviderError(f"{label} failed: {_format_http_error(exc, redact)}", retryable=True) from exc
        raise ProviderError(f"{label}: exceeded maximum redirects ({max_redirects})", retryable=False)
    finally:
        if owns_client:
            http.close()
