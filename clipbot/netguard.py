"""Shared network SSRF guard, pinned HTTP(S) client, path containment, and error sanitization."""

from __future__ import annotations

import contextlib
import http.client
import ipaddress
import os
import re
import socket
import ssl
import tempfile
import time
import urllib.parse
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal


class SSRFError(ValueError):
    """Raised when an outbound URL or redirect targets a disallowed scheme, host, or address."""


@dataclass(frozen=True)
class PinnedTarget:
    url: str
    scheme: str
    host: str
    port: int
    host_header: str
    path_and_query: str
    family: int
    sockaddr: tuple
    is_loopback: bool


@dataclass(frozen=True)
class HTTPResponseData:
    status: int
    headers: dict[str, str]
    body: bytes


_SENSITIVE_SUFFIXES = frozenset({".db", ".sqlite", ".sqlite3", ".env", ".py", ".pyc", ".pem", ".key", ".p12"})
_SENSITIVE_DIR_PARTS = frozenset({".git", ".ssh", ".gnupg", ".aws", ".kube"})
_URI_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_ABS_POSIX_PATH_RE = re.compile(
    r"(?<![:/A-Za-z0-9_.-])/(?:Users|home|var|tmp|private|etc|opt|usr|System|Library|Volumes|srv|root)(?:/[^\s\"':,\])]+)+"
)
_ABS_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s\"':,\])]+")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_NUMERIC_LABEL_RE = re.compile(r"^(?:0[xX][0-9a-fA-F]+|[0-9]+)$")


def _to_ascii_host(host: str) -> str:
    """Convert non-IPv6 hostnames to ASCII punycode, rejecting invalid IDNA labels."""
    if ":" in host:
        return host
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise SSRFError(f"invalid URL hostname: {host}") from exc


def _reject_non_canonical_ipv4(host: str) -> None:
    """Reject non-canonical IPv4 literals (octal/08/09, hex, integer, shorthand, IDNA fullwidth, trailing dot)."""
    raw_stripped = host.rstrip(".")
    if not raw_stripped:
        raise SSRFError("URL is missing a hostname")
    if ":" in raw_stripped:
        return
    ascii_host = _to_ascii_host(host)
    stripped = ascii_host.rstrip(".")
    if not stripped:
        raise SSRFError("URL is missing a hostname")

    is_aton = False
    try:
        socket.inet_aton(stripped)
        is_aton = True
    except OSError:
        pass
    labels = stripped.split(".")
    all_numeric_labels = bool(labels) and all(bool(_NUMERIC_LABEL_RE.fullmatch(lbl)) for lbl in labels)
    if is_aton or all_numeric_labels:
        try:
            canonical_v4 = str(ipaddress.IPv4Address(stripped))
        except ValueError as exc:
            raise SSRFError(f"non-canonical IPv4 host is not allowed: {host}") from exc
        if canonical_v4 != stripped or host != raw_stripped or stripped != raw_stripped:
            raise SSRFError(f"non-canonical IPv4 host is not allowed: {host}")


def sanitize_error_message(exc_or_msg: Exception | str, max_len: int = 240) -> str:
    """Redact local filesystem paths and collapse whitespace in error strings."""
    text = str(exc_or_msg or "")
    text = _ABS_POSIX_PATH_RE.sub("[path]", text)
    text = _ABS_WIN_PATH_RE.sub("[path]", text)
    text = " ".join(text.split()).strip()
    if len(text) > max_len:
        text = text[: max_len - 3].rstrip() + "..."
    return text or "operation failed"


def resolve_allowed_media_roots(output_dir: Path, workspace_dir: Path) -> list[Path]:
    """Resolve allowed local media roots from CLIPBOT_MEDIA_ROOT or safe service defaults."""
    raw = os.environ.get("CLIPBOT_MEDIA_ROOT", "").strip()
    if raw:
        try:
            roots = [Path(p.strip()).expanduser().resolve() for p in raw.split(os.pathsep) if p.strip()]
        except (OSError, RuntimeError) as exc:
            raise ValueError("invalid allowed media root") from exc
        return roots or [output_dir.resolve()]
    return [output_dir.resolve(), workspace_dir.resolve(), Path(tempfile.gettempdir()).resolve()]


def ensure_contained_path(path: str | Path, root: Path) -> Path:
    """Verify a resolved path lies inside `root`, preventing symlink/traversal escapes."""
    resolved = Path(path).resolve(strict=False)
    resolved_root = root.resolve(strict=False)
    if not resolved.is_relative_to(resolved_root):
        raise PermissionError("requested file is outside allowed output directory")
    return resolved


def validate_local_media_path(
    raw_path: str,
    *,
    allowed_roots: Sequence[Path] | None,
    kind: Literal["source", "srt"],
    max_srt_bytes: int = 10 * 1024 * 1024,
) -> Path:
    """Validate and resolve a local media or SRT path without leaking host paths in errors."""
    cleaned = (raw_path or "").strip()
    if not cleaned or "\x00" in cleaned:
        raise ValueError(f"invalid {kind} path")
    if _URI_SCHEME_RE.match(cleaned):
        raise ValueError(f"{kind} path must be a local file path")

    try:
        candidate = Path(cleaned).expanduser().resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"invalid {kind} path") from exc

    if candidate.name.startswith(".") or any(part in _SENSITIVE_DIR_PARTS for part in candidate.parts):
        raise PermissionError(f"{kind} path cannot reference hidden or credential files")
    if kind == "source" and candidate.suffix.lower() in _SENSITIVE_SUFFIXES:
        raise PermissionError(f"{kind} file type is not permitted")
    if kind == "srt" and candidate.suffix.lower() != ".srt":
        raise ValueError("srt_path must have a .srt extension")

    if allowed_roots is not None:
        try:
            resolved_roots = [Path(r).expanduser().resolve(strict=False) for r in allowed_roots]
        except (OSError, RuntimeError) as exc:
            raise ValueError("invalid allowed media root") from exc
        if not any(candidate.is_relative_to(root) for root in resolved_roots):
            raise PermissionError(f"{kind} path is outside allowed media directories")

    try:
        if not candidate.is_file():
            raise FileNotFoundError(f"{kind} file not found")
        if kind == "srt" and candidate.stat().st_size > max_srt_bytes:
            raise ValueError("srt_path exceeds maximum allowed size")
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ValueError(f"invalid {kind} path") from exc

    return candidate


def webhook_loopback_allowed() -> bool:
    """Allow local http:// loopback webhooks when explicitly opted in or running unauthenticated locally."""
    flag = os.environ.get("CLIPBOT_ALLOW_LOCAL_WEBHOOK", "").strip()
    if flag == "1":
        return True
    if flag == "0":
        return False
    return not bool(os.environ.get("CLIPBOT_API_TOKEN", "").strip())


def _is_forbidden_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_loopback: bool) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_loopback:
        return not allow_loopback
    return (
        ip.is_private
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    )


def validate_and_pin_url(
    url: str,
    *,
    allow_http: bool = False,
    allow_loopback: bool = False,
) -> PinnedTarget:
    """Validate URL scheme/host/credentials and pin resolved public IP(s) against SSRF/DNS rebinding."""
    clean = (url or "").strip()
    if not clean or clean.startswith("-") or any(ord(c) <= 32 or ord(c) == 127 for c in clean):
        raise SSRFError("URL contains invalid characters or leading dash")

    try:
        parsed = urllib.parse.urlsplit(clean)
    except ValueError as exc:
        raise SSRFError("URL is invalid") from exc
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise SSRFError("URL must use https:// or http://")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise SSRFError("embedded URL credentials are not allowed")

    host = (parsed.hostname or "").strip()
    if not host:
        raise SSRFError("URL is missing a hostname")
    _reject_non_canonical_ipv4(host)
    ascii_host = _to_ascii_host(host)
    host_stripped = ascii_host.rstrip(".")
    host_lower = host_stripped.lower()
    is_loopback_host = host_lower in _LOOPBACK_HOSTS

    if scheme == "http" and not allow_http and not (allow_loopback and is_loopback_host):
        raise SSRFError("URL must use https://")

    try:
        raw_port = parsed.port
    except ValueError as exc:
        raise SSRFError("URL port is invalid") from exc
    if raw_port == 0:
        raise SSRFError("URL port is invalid")
    port = (443 if scheme == "https" else 80) if raw_port is None else raw_port

    try:
        infos = socket.getaddrinfo(ascii_host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise SSRFError(f"failed to resolve host: {ascii_host}") from exc

    if not infos:
        raise SSRFError(f"host resolved to no addresses: {ascii_host}")

    pinned_family: int | None = None
    pinned_sockaddr: tuple | None = None
    loopback_only = is_loopback_host and allow_loopback

    for family, _socktype, _proto, _canonname, sockaddr in infos:
        addr_raw = str(sockaddr[0])
        if "%" in addr_raw:
            raise SSRFError("scoped IPv6 zone addresses are not allowed")
        try:
            ip = ipaddress.ip_address(addr_raw)
        except ValueError as exc:
            raise SSRFError("invalid resolved IP address") from exc
        if _is_forbidden_ip(ip, allow_loopback=loopback_only):
            raise SSRFError(f"blocked non-public target IP for host {ascii_host}")
        if pinned_sockaddr is None:
            pinned_family = family
            pinned_sockaddr = sockaddr

    assert pinned_family is not None and pinned_sockaddr is not None
    default_port = 443 if scheme == "https" else 80
    host_part = f"[{ascii_host}]" if ":" in ascii_host else ascii_host
    host_header = host_part if port == default_port else f"{host_part}:{port}"
    safe_path = urllib.parse.quote(parsed.path or "/", safe="/%:@&=+$,;~!'()*")
    safe_query = urllib.parse.quote(parsed.query, safe="=&+%/:@$,;~!'()*?") if parsed.query else ""
    path_and_query = safe_path + (f"?{safe_query}" if safe_query else "")

    return PinnedTarget(
        url=clean,
        scheme=scheme,
        host=ascii_host,
        port=port,
        host_header=host_header,
        path_and_query=path_and_query,
        family=pinned_family,
        sockaddr=pinned_sockaddr,
        is_loopback=loopback_only,
    )


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, target: PinnedTarget, timeout: float) -> None:
        super().__init__(_to_ascii_host(target.host), port=target.port, timeout=timeout)
        self._target = target

    def connect(self) -> None:
        sock = socket.socket(self._target.family, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self._target.sockaddr)
        except Exception:
            sock.close()
            raise
        self.sock = sock


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, target: PinnedTarget, timeout: float) -> None:
        super().__init__(_to_ascii_host(target.host), port=target.port, timeout=timeout, context=ssl.create_default_context())
        self._target = target

    def connect(self) -> None:
        raw_sock = socket.socket(self._target.family, socket.SOCK_STREAM)
        raw_sock.settimeout(self.timeout)
        try:
            raw_sock.connect(self._target.sockaddr)
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=_to_ascii_host(self._target.host))
        except Exception:
            raw_sock.close()
            raise


def _parse_retry_after(raw: str | None) -> float | None:
    if not raw:
        return None
    try:
        return max(0.0, min(5.0, float(raw.strip())))
    except ValueError:
        return None


def request_bytes(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    body_path: Path | None = None,
    allow_http: bool = False,
    allow_loopback: bool = False,
    timeout_s: float = 25.0,
    max_bytes: int = 2 * 1024 * 1024,
    max_retries: int = 2,
) -> HTTPResponseData:
    """Execute a DNS-pinned HTTP(S) request with redirect blocking, bounded read, and 429/5xx retries."""
    pinned = validate_and_pin_url(url, allow_http=allow_http, allow_loopback=allow_loopback)
    req_headers = dict(headers or {})
    req_headers["Host"] = pinned.host_header

    if body_path is not None:
        file_size = body_path.stat().st_size
        req_headers["Content-Length"] = str(file_size)
    elif body is not None:
        req_headers["Content-Length"] = str(len(body))

    last_exc: Exception | None = None
    for attempt in range(max_retries + 1):
        conn: http.client.HTTPConnection | None = None
        try:
            conn = (
                _PinnedHTTPSConnection(pinned, timeout=timeout_s)
                if pinned.scheme == "https"
                else _PinnedHTTPConnection(pinned, timeout=timeout_s)
            )
            conn.putrequest(method, pinned.path_and_query, skip_host=True, skip_accept_encoding=False)
            for k, v in req_headers.items():
                conn.putheader(k, v)
            conn.endheaders()

            if body_path is not None:
                with body_path.open("rb") as fh:
                    while True:
                        chunk = fh.read(65536)
                        if not chunk:
                            break
                        conn.send(chunk)
            elif body is not None:
                conn.send(body)

            resp = conn.getresponse()
            if 300 <= resp.status < 400:
                raise SSRFError(f"outbound HTTP redirect ({resp.status}) is not allowed")

            buf = bytearray()
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise SSRFError("response exceeded maximum allowed size")
            if method.upper() != "HEAD" and getattr(resp, "length", None):
                raise http.client.IncompleteRead(bytes(buf), int(resp.length))

            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            if resp.status in (429, 500, 502, 503, 504) and attempt < max_retries:
                delay = _parse_retry_after(resp_headers.get("retry-after"))
                if delay is None:
                    delay = 0.25 * (2**attempt)
                if delay > 0:
                    time.sleep(delay)
                continue

            return HTTPResponseData(status=resp.status, headers=resp_headers, body=bytes(buf))
        except SSRFError:
            raise
        except (OSError, TimeoutError, http.client.HTTPException) as exc:
            last_exc = exc
            if attempt < max_retries:
                time.sleep(0.25 * (2**attempt))
                continue
            raise
        finally:
            if conn is not None:
                with contextlib.suppress(OSError, http.client.HTTPException):
                    conn.close()

    assert last_exc is not None
    raise last_exc
