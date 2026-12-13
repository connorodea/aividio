"""Approved web-page and RSS/Atom feed research sources plus deterministic claim-to-source verification.

Every outbound fetch enforces:
1. Strict URL scheme (`https` by default; `http` only when `allow_http=True` for local fixtures) and zero userinfo.
2. Exact-or-subdomain host allowlisting (`is_domain_allowed`) immune to suffix spoofing (`evilreuters.com`).
3. DNS/IP SSRF validation (`validate_public_address`) rejecting loopback, RFC1918 private, link-local / cloud
   metadata (`169.254.169.254`, `fe80::/10`), CGNAT (`100.64.0.0/10`), IPv4-mapped IPv6, multicast, reserved, and
   any non-global address on every resolved RR.
4. Manual per-hop redirect validation (`follow_redirects=False`, capped at `max_redirects`) re-checking scheme,
   domain allowlist, and public IP before issuing any redirect request.
5. Explicit `timeout_s` and streaming `max_bytes` enforcement without unbounded response buffering.
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
import socket
import xml.etree.ElementTree as ET  # noqa: S405 - DOCTYPE and ENTITY declarations are rejected prior to parsing
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Literal
from urllib.parse import urljoin, urlsplit

import httpx

from video_studio.providers.base import ProviderError
from video_studio.research.http import USER_AGENT

AddressInfo = tuple[object, ...]
AddressResolver = Callable[[str, int], Sequence[AddressInfo]]

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_RETRYABLE_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_BENCHMARK_NET = ipaddress.ip_network("198.18.0.0/15")
_STRIP_HTML_TAGS = frozenset({"script", "style", "noscript", "template", "svg", "iframe"})
_BLOCK_HTML_TAGS = frozenset(
    {
        "article",
        "aside",
        "blockquote",
        "br",
        "dd",
        "div",
        "dl",
        "dt",
        "figcaption",
        "footer",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "td",
        "th",
        "tr",
        "ul",
    }
)
_UNSAFE_XML_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


class ResearchSecurityError(ProviderError):
    """Non-retryable security or policy violation during research source ingestion."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False)


class SSRFBlockedError(ResearchSecurityError):
    """Blocked URL scheme, credentials, unapproved domain, or non-global IP target."""


class SourceFetchLimitError(ResearchSecurityError):
    """Response exceeded `max_bytes` or redirect chain exceeded `max_redirects`."""


class UnsafeXmlError(ResearchSecurityError):
    """Feed XML contained forbidden `<!DOCTYPE` or `<!ENTITY` declarations."""


class ClaimVerificationError(ProviderError, ValueError):
    """Strict claim-to-source verification failed on one or more unsupported claims."""

    def __init__(self, message: str, *, audit: ClaimLinkAudit | None = None) -> None:
        super().__init__(message, retryable=False)
        self.audit = audit


def normalize_whitespace(text: str) -> str:
    """Collapse arbitrary runs of Unicode whitespace into single ASCII spaces."""
    return " ".join(text.split())


def compute_content_sha256(body: str) -> str:
    """Canonical hex SHA-256 over whitespace-normalized UTF-8 text."""
    return hashlib.sha256(normalize_whitespace(body).encode("utf-8")).hexdigest()


def _utc_iso(clock: Callable[[], datetime] | None = None) -> str:
    now = clock() if clock is not None else datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    else:
        now = now.astimezone(UTC)
    return now.isoformat().replace("+00:00", "Z")


def _normalize_host(raw_host: str) -> str:
    host = raw_host.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    host = host.rstrip(".").lower()
    if not host or any(ord(ch) <= 32 or ord(ch) == 127 for ch in host):
        return ""
    if any(sep in host for sep in ("/", "\\", "@", "?")):
        return ""
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    if ":" in host:
        return ""
    try:
        return host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return ""


def _unwrap_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, ...]:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return (ip.ipv4_mapped,)
        if ip.sixtofour is not None:
            return (ip.sixtofour,)
        if ip.teredo is not None:
            return ip.teredo
    return (ip,)


def _check_single_ip_public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> tuple[bool, str]:
    if ip.is_loopback:
        return False, "loopback"
    if ip.is_link_local:
        return False, "link-local / metadata"
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET:
        return False, "CGNAT shared address space"
    if ip.is_private:
        return False, "private network"
    if ip.is_multicast:
        return False, "multicast"
    if ip.is_unspecified:
        return False, "unspecified"
    if ip.is_reserved or (isinstance(ip, ipaddress.IPv4Address) and ip in _BENCHMARK_NET):
        return False, "reserved"
    if not ip.is_global:
        return False, "non-global"
    return True, "global"


def _is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> tuple[bool, str]:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _check_single_ip_public(ip.ipv4_mapped)
    for candidate in _unwrap_ip(ip):
        ok, reason = _check_single_ip_public(candidate)
        if not ok:
            return False, reason
    return _check_single_ip_public(ip)


def is_domain_allowed(host: str, allowed_domains: Sequence[str]) -> bool:
    """True when `host` equals or is a subdomain of an entry in `allowed_domains`."""
    if isinstance(allowed_domains, (str, bytes)):
        raise ValueError("allowed_domains must be a sequence of domain strings, not a single string")
    if "%" in host:
        return False
    cand = _normalize_host(host)
    if not cand:
        return False
    if cand == "localhost" or cand.endswith((".localhost", ".local", ".internal")):
        return False

    try:
        cand_ip = ipaddress.ip_address(cand)
    except ValueError:
        cand_ip = None

    for raw_domain in allowed_domains:
        norm_domain = _normalize_host(raw_domain)
        if not norm_domain or norm_domain.startswith("."):
            continue
        if cand_ip is not None:
            try:
                allowed_ip = ipaddress.ip_address(norm_domain)
            except ValueError:
                continue
            if cand_ip == allowed_ip and _is_public_ip(cand_ip)[0]:
                return True
            continue
        if cand == norm_domain or cand.endswith("." + norm_domain):
            return True
    return False


def _default_resolver(host: str, port: int) -> Sequence[AddressInfo]:
    return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)


def validate_public_address(
    host: str,
    port: int = 443,
    *,
    resolver: AddressResolver | None = None,
) -> tuple[str, ...]:
    """Resolve `host` and verify every returned IP address is globally routable."""
    if "%" in host:
        raise SSRFBlockedError(f"Zone-scoped IPv6 address is forbidden: {host!r}")
    cand = _normalize_host(host)
    if not cand:
        raise SSRFBlockedError(f"Invalid or empty host: {host!r}")
    if cand == "localhost" or cand.endswith((".localhost", ".local", ".internal")):
        raise SSRFBlockedError(f"Local hostname is forbidden: {cand!r}")

    try:
        literal_ip = ipaddress.ip_address(cand)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        ok, reason = _is_public_ip(literal_ip)
        if not ok:
            raise SSRFBlockedError(f"Blocked {reason} IP address {cand}")
        return (str(literal_ip),)

    resolve_fn = resolver if resolver is not None else _default_resolver
    try:
        infos = resolve_fn(cand, port)
    except SSRFBlockedError:
        raise
    except OSError as exc:
        raise ProviderError(f"DNS resolution failed for {cand!r}: {exc}", retryable=True) from exc

    if not infos:
        raise SSRFBlockedError(f"DNS resolution returned no addresses for {cand!r}")

    validated: list[str] = []
    for info in infos:
        if len(info) < 5 or not isinstance(info[4], tuple) or not info[4]:
            raise SSRFBlockedError(f"Malformed address record for {cand!r}")
        raw_addr = str(info[4][0])
        if "%" in raw_addr:
            raise SSRFBlockedError(f"Blocked scoped address {raw_addr!r} for {cand!r}")
        try:
            ip_obj = ipaddress.ip_address(raw_addr)
        except ValueError as exc:
            raise SSRFBlockedError(f"Invalid resolved IP {raw_addr!r} for {cand!r}") from exc
        ok, reason = _is_public_ip(ip_obj)
        if not ok:
            raise SSRFBlockedError(f"Host {cand!r} resolved to blocked {reason} IP {ip_obj}")
        canonical = str(ip_obj)
        if canonical not in validated:
            validated.append(canonical)
    return tuple(validated)


@dataclass(frozen=True)
class SourceFetchPolicy:
    """Network security and resource bounds for approved web/feed adapters."""

    allowed_domains: tuple[str, ...]
    allow_http: bool = False
    max_bytes: int = 1_048_576
    timeout_s: float = 10.0
    max_redirects: int = 3

    def __post_init__(self) -> None:
        if isinstance(self.allowed_domains, (str, bytes)):
            raise ValueError("allowed_domains must be a sequence of domain names, not a string")
        cleaned: list[str] = []
        for raw in self.allowed_domains:
            if not isinstance(raw, str):
                raise ValueError("every entry in allowed_domains must be a string")
            norm = _normalize_host(raw)
            if not norm or norm.startswith("."):
                raise ValueError(f"invalid domain in allowed_domains: {raw!r}")
            if norm not in cleaned:
                cleaned.append(norm)
        if not cleaned:
            raise ValueError("allowed_domains must not be empty")
        if self.timeout_s <= 0.0 or self.timeout_s > 30.0:
            raise ValueError("timeout_s must satisfy 0 < timeout_s <= 30.0")
        if self.max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        if self.max_redirects < 0 or self.max_redirects > 10:
            raise ValueError("max_redirects must satisfy 0 <= max_redirects <= 10")
        object.__setattr__(self, "allowed_domains", tuple(cleaned))


@dataclass(frozen=True)
class SourceDocument:
    """Fetched and normalized source document with canonical content checksum."""

    source_id: str
    url: str
    title: str
    body: str
    content_sha256: str
    fetched_at: str
    published_at: str | None = None
    kind: Literal["web_page", "feed_entry"] = "web_page"


def _validate_url_target(
    url: str,
    policy: SourceFetchPolicy,
    *,
    resolve_dns: bool,
    resolver: AddressResolver | None = None,
) -> tuple[str, int]:
    raw = url.strip()
    if not raw or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise SSRFBlockedError("URL is empty or contains control characters")

    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    allowed_schemes = {"https", "http"} if policy.allow_http else {"https"}
    if scheme not in allowed_schemes:
        raise SSRFBlockedError(f"Disallowed URL scheme {scheme!r} for {raw!r}")

    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise SSRFBlockedError("Credentials in URL userinfo are forbidden")

    host = parts.hostname
    if not host:
        raise SSRFBlockedError(f"Missing hostname in URL {raw!r}")

    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise SSRFBlockedError(f"Invalid port in URL {raw!r}") from exc

    # Validate IP literals up front so non-public IPs get explicit SSRF category messages even if listed.
    cand_host = _normalize_host(host)
    if not cand_host:
        raise SSRFBlockedError(f"Invalid hostname {host!r} in URL {raw!r}")
    try:
        literal_ip = ipaddress.ip_address(cand_host)
    except ValueError:
        literal_ip = None
    if literal_ip is not None:
        ok, reason = _is_public_ip(literal_ip)
        if not ok:
            raise SSRFBlockedError(f"Blocked {reason} IP literal {literal_ip} in URL")

    if not is_domain_allowed(cand_host, policy.allowed_domains):
        raise SSRFBlockedError(f"Host {cand_host!r} is not in allowed_domains")

    if resolve_dns:
        validate_public_address(cand_host, port, resolver=resolver)

    return cand_host, port


def _fetch_checked_bytes(
    url: str,
    policy: SourceFetchPolicy,
    *,
    transport: httpx.BaseTransport | None = None,
    resolver: AddressResolver | None = None,
    accept: str = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
) -> tuple[str, bytes, str]:
    current_url = url.strip()
    headers = {"User-Agent": USER_AGENT, "Accept": accept}

    with httpx.Client(transport=transport, follow_redirects=False) as client:
        for hop in range(policy.max_redirects + 1):
            _validate_url_target(current_url, policy, resolve_dns=True, resolver=resolver)
            try:
                with client.stream(
                    "GET",
                    current_url,
                    headers=headers,
                    timeout=policy.timeout_s,
                ) as resp:
                    if resp.status_code in _REDIRECT_STATUSES:
                        location = resp.headers.get("Location", "").strip()
                        if not location:
                            raise ProviderError(
                                f"Redirect HTTP {resp.status_code} from {current_url} missing Location header",
                                retryable=False,
                            )
                        if hop >= policy.max_redirects:
                            raise SourceFetchLimitError(
                                f"Redirect chain exceeded max_redirects={policy.max_redirects} at {current_url}"
                            )
                        current_url = urljoin(current_url, location)
                        continue

                    if resp.status_code != 200:
                        raise ProviderError(
                            f"HTTP {resp.status_code} fetching {current_url}",
                            retryable=resp.status_code in _RETRYABLE_STATUSES,
                        )

                    cl_header = resp.headers.get("Content-Length")
                    if cl_header is not None:
                        cl_clean = cl_header.strip()
                        if cl_clean.isdigit() and int(cl_clean) > policy.max_bytes:
                            raise SourceFetchLimitError(
                                f"Content-Length {cl_clean} exceeds max_bytes={policy.max_bytes}"
                            )

                    buf = bytearray()
                    for chunk in resp.iter_bytes():
                        if len(buf) + len(chunk) > policy.max_bytes:
                            raise SourceFetchLimitError(
                                f"Streamed response exceeded max_bytes={policy.max_bytes} from {current_url}"
                            )
                        buf.extend(chunk)
                    encoding = resp.encoding or "utf-8"
            except httpx.TimeoutException as exc:
                raise ProviderError(
                    f"Timed out after {policy.timeout_s}s fetching {current_url}: {type(exc).__name__}",
                    retryable=True,
                ) from exc
            except httpx.RequestError as exc:
                raise ProviderError(
                    f"Network error fetching {current_url}: {type(exc).__name__}",
                    retryable=True,
                ) from exc

            raw_bytes = bytes(buf)
            try:
                decoded = raw_bytes.decode(encoding, errors="replace")
            except LookupError:
                decoded = raw_bytes.decode("utf-8", errors="replace")
            return current_url, raw_bytes, decoded

    raise SourceFetchLimitError(f"Redirect chain exceeded max_redirects={policy.max_redirects}")


class _ReadableHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_stack: list[str] = []
        self._in_title = False
        self._title_parts: list[str] = []
        self._body_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in _STRIP_HTML_TAGS:
            self._skip_stack.append(lower)
            return
        if self._skip_stack:
            return
        if lower == "title":
            self._in_title = True
        elif lower in _BLOCK_HTML_TAGS:
            self._body_parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in self._skip_stack:
            while self._skip_stack:
                popped = self._skip_stack.pop()
                if popped == lower:
                    break
            return
        if self._skip_stack:
            return
        if lower == "title":
            self._in_title = False
        elif lower in _BLOCK_HTML_TAGS:
            self._body_parts.append(" ")

    def handle_data(self, data: str) -> None:
        if self._skip_stack:
            return
        if self._in_title:
            self._title_parts.append(data)
        else:
            self._body_parts.append(data)

    def result(self) -> tuple[str, str]:
        return normalize_whitespace("".join(self._title_parts)), normalize_whitespace("".join(self._body_parts))


def extract_readable_html(html_text: str) -> tuple[str, str]:
    """Extract `(title, clean_body)` from HTML while stripping scripts, styles, noscript, and templates."""
    parser = _ReadableHTMLParser()
    parser.feed(html_text)
    parser.close()
    return parser.result()


def _strip_html_fragment(fragment: str) -> str:
    if "<" not in fragment and "&" not in fragment:
        return normalize_whitespace(fragment)
    title, body = extract_readable_html(fragment)
    return normalize_whitespace(f"{title} {body}") if title and body else (body or title)


class ApprovedWebPageAdapter:
    """Fetches an allowlisted web page and extracts clean text with canonical SHA-256 provenance."""

    def __init__(
        self,
        policy: SourceFetchPolicy,
        *,
        transport: httpx.BaseTransport | None = None,
        resolver: AddressResolver | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.policy = policy
        self._transport = transport
        self._resolver = resolver
        self._clock = clock

    def fetch(self, url: str, *, source_id: str | None = None) -> SourceDocument:
        final_url, _, html_text = _fetch_checked_bytes(
            url,
            self.policy,
            transport=self._transport,
            resolver=self._resolver,
        )
        title, body = extract_readable_html(html_text)
        if not body:
            raise ProviderError(f"No readable body text found at {final_url}", retryable=False)
        resolved_title = title or final_url
        sid = source_id or f"web:{hashlib.sha256(final_url.encode('utf-8')).hexdigest()[:12]}"
        return SourceDocument(
            source_id=sid,
            url=final_url,
            title=resolved_title,
            body=body,
            content_sha256=compute_content_sha256(body),
            fetched_at=_utc_iso(self._clock),
            published_at=None,
            kind="web_page",
        )


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _child_text(parent: ET.Element, names: tuple[str, ...]) -> str:
    for child in parent:
        if _local_name(child.tag) in names:
            raw = "".join(child.itertext()).strip()
            if raw:
                return raw
    return ""


def _atom_entry_link(entry: ET.Element) -> str:
    fallback = ""
    for child in entry:
        if _local_name(child.tag) != "link":
            continue
        href = (child.attrib.get("href") or "".join(child.itertext())).strip()
        if not href:
            continue
        rel = (child.attrib.get("rel") or "alternate").strip().lower()
        if rel == "alternate":
            return href
        if not fallback:
            fallback = href
    return fallback


def _reject_unsafe_xml(raw_bytes: bytes, xml_text: str) -> None:
    ascii_probe = raw_bytes.decode("latin-1", errors="ignore").replace("\x00", "")
    if _UNSAFE_XML_RE.search(xml_text) or _UNSAFE_XML_RE.search(ascii_probe):
        raise UnsafeXmlError("XML feed rejected: DOCTYPE and ENTITY declarations are forbidden")


class ApprovedFeedAdapter:
    """Fetches an allowlisted RSS 2.0 or Atom feed safely and parses entries into `SourceDocument`s."""

    def __init__(
        self,
        policy: SourceFetchPolicy,
        *,
        transport: httpx.BaseTransport | None = None,
        resolver: AddressResolver | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.policy = policy
        self._transport = transport
        self._resolver = resolver
        self._clock = clock

    def fetch(self, url: str, *, max_entries: int = 50) -> list[SourceDocument]:
        if max_entries <= 0:
            raise ValueError("max_entries must be positive")
        final_url, raw_bytes, xml_text = _fetch_checked_bytes(
            url,
            self.policy,
            transport=self._transport,
            resolver=self._resolver,
            accept="application/rss+xml,application/atom+xml,application/xml,text/xml;q=0.9,*/*;q=0.5",
        )
        _reject_unsafe_xml(raw_bytes, xml_text)
        try:
            root = ET.fromstring(xml_text.lstrip("\ufeff"))  # noqa: S314 - DOCTYPE/ENTITY rejected above
        except ET.ParseError as exc:
            raise ProviderError(f"Malformed feed XML from {final_url}: {exc}", retryable=False) from exc

        fetched_at = _utc_iso(self._clock)
        root_name = _local_name(root.tag).lower()
        docs: list[SourceDocument] = []

        if root_name in {"rss", "rdf"}:
            items: list[ET.Element] = []
            for elem in root.iter():
                if _local_name(elem.tag).lower() == "item":
                    items.append(elem)
            for idx, item in enumerate(items[:max_entries]):
                raw_title = _child_text(item, ("title",))
                raw_link = _child_text(item, ("link",))
                raw_summary = _child_text(item, ("encoded", "description"))
                raw_pub = _child_text(item, ("pubDate", "date"))
                raw_guid = _child_text(item, ("guid",))
                docs.append(
                    self._build_entry_doc(
                        feed_url=final_url,
                        index=idx,
                        raw_id=raw_guid,
                        raw_title=raw_title,
                        raw_link=raw_link,
                        raw_summary=raw_summary,
                        raw_published=raw_pub,
                        fetched_at=fetched_at,
                    )
                )
            return docs

        if root_name == "feed":
            entries = [child for child in root if _local_name(child.tag).lower() == "entry"]
            for idx, entry in enumerate(entries[:max_entries]):
                raw_title = _child_text(entry, ("title",))
                raw_link = _atom_entry_link(entry)
                raw_summary = _child_text(entry, ("content", "summary"))
                raw_pub = _child_text(entry, ("published", "updated"))
                raw_id = _child_text(entry, ("id",))
                docs.append(
                    self._build_entry_doc(
                        feed_url=final_url,
                        index=idx,
                        raw_id=raw_id,
                        raw_title=raw_title,
                        raw_link=raw_link,
                        raw_summary=raw_summary,
                        raw_published=raw_pub,
                        fetched_at=fetched_at,
                    )
                )
            return docs

        raise ProviderError(f"Unsupported XML feed root element {root.tag!r}", retryable=False)

    def _build_entry_doc(
        self,
        *,
        feed_url: str,
        index: int,
        raw_id: str,
        raw_title: str,
        raw_link: str,
        raw_summary: str,
        raw_published: str,
        fetched_at: str,
    ) -> SourceDocument:
        entry_url = urljoin(feed_url, raw_link) if raw_link else feed_url
        _validate_url_target(entry_url, self.policy, resolve_dns=False)

        title = _strip_html_fragment(raw_title) or entry_url
        body = _strip_html_fragment(raw_summary) or title
        ident = raw_id or raw_link or f"{feed_url}#{index}"
        digest = hashlib.sha256(f"{feed_url}|{ident}".encode()).hexdigest()[:12]
        published_at = normalize_whitespace(raw_published) if raw_published.strip() else None
        return SourceDocument(
            source_id=f"feed:{digest}",
            url=entry_url,
            title=title,
            body=body,
            content_sha256=compute_content_sha256(body),
            fetched_at=fetched_at,
            published_at=published_at,
            kind="feed_entry",
        )


@dataclass(frozen=True)
class ClaimInput:
    """Candidate factual claim paired with its purported source ID and verbatim excerpt."""

    claim_text: str
    source_id: str
    excerpt: str
    content_sha256: str | None = None


@dataclass(frozen=True)
class ClaimSourceLink:
    """Deterministically verified link from a factual claim to a fetched `SourceDocument`."""

    claim_text: str
    source_id: str
    url: str
    excerpt: str
    content_sha256: str
    retrieved_at: str

    @property
    def fetched_at(self) -> str:
        return self.retrieved_at


@dataclass(frozen=True)
class RejectedClaim:
    """Unsupported or unverifiable claim flagged by `verify_claim_links`."""

    claim_text: str
    source_id: str
    reason: str


@dataclass(frozen=True)
class ClaimLinkAudit:
    """Audit result produced by `verify_claim_links`."""

    passed: bool
    verified_links: tuple[ClaimSourceLink, ...]
    rejected_claims: tuple[RejectedClaim, ...]


def verify_claim_links(
    claims: Sequence[ClaimInput],
    sources: Sequence[SourceDocument] | Mapping[str, SourceDocument],
    *,
    strict: bool = False,
    require_all_supported: bool = False,
) -> ClaimLinkAudit:
    """Verify every claim cites a known `SourceDocument` with a matching SHA-256 and verbatim quote."""
    source_map: dict[str, SourceDocument] = (
        dict(sources) if isinstance(sources, Mapping) else {doc.source_id: doc for doc in sources}
    )

    verified: list[ClaimSourceLink] = []
    rejected: list[RejectedClaim] = []

    for claim in claims:
        claim_norm = normalize_whitespace(claim.claim_text)
        sid = claim.source_id.strip()
        excerpt_norm = normalize_whitespace(claim.excerpt)

        if not claim_norm:
            rejected.append(RejectedClaim(claim_text=claim.claim_text, source_id=sid, reason="claim_text is empty"))
            continue
        if not sid:
            rejected.append(
                RejectedClaim(claim_text=claim_norm, source_id="", reason="claim is uncited (missing source_id)")
            )
            continue
        source = source_map.get(sid)
        if source is None:
            rejected.append(RejectedClaim(claim_text=claim_norm, source_id=sid, reason=f"unknown source_id {sid!r}"))
            continue
        if not excerpt_norm:
            rejected.append(RejectedClaim(claim_text=claim_norm, source_id=sid, reason="claim excerpt is empty"))
            continue

        source_body_norm = normalize_whitespace(source.body)
        actual_sha = compute_content_sha256(source_body_norm)
        if source.content_sha256 != actual_sha:
            rejected.append(
                RejectedClaim(
                    claim_text=claim_norm,
                    source_id=sid,
                    reason="source content_sha256 does not match source body",
                )
            )
            continue
        if claim.content_sha256 is not None and claim.content_sha256.strip() != source.content_sha256:
            rejected.append(
                RejectedClaim(
                    claim_text=claim_norm,
                    source_id=sid,
                    reason="claim content_sha256 does not match source content_sha256",
                )
            )
            continue
        if excerpt_norm not in source_body_norm:
            rejected.append(
                RejectedClaim(
                    claim_text=claim_norm,
                    source_id=sid,
                    reason="excerpt not found verbatim in source body",
                )
            )
            continue

        verified.append(
            ClaimSourceLink(
                claim_text=claim_norm,
                source_id=source.source_id,
                url=source.url,
                excerpt=excerpt_norm,
                content_sha256=source.content_sha256,
                retrieved_at=source.fetched_at,
            )
        )

    audit = ClaimLinkAudit(
        passed=len(rejected) == 0,
        verified_links=tuple(verified),
        rejected_claims=tuple(rejected),
    )
    if (strict or require_all_supported) and not audit.passed:
        summary = "; ".join(f"{r.source_id or '<uncited>'}: {r.reason}" for r in rejected[:5])
        raise ClaimVerificationError(
            f"Rejected {len(rejected)} unsupported claim(s): {summary}",
            audit=audit,
        )
    return audit


def allowed_domains_from_urls(urls: Sequence[str]) -> tuple[str, ...]:
    """Derive a deduplicated allowlist of normalized hostnames from approved source URLs (e.g. channel config)."""
    domains: list[str] = []
    seen: set[str] = set()
    for raw in urls:
        text = str(raw).strip()
        if not text:
            continue
        parts = urlsplit(text)
        host = parts.hostname or ""
        norm = _normalize_host(host)
        if not norm or norm == "localhost" or norm.endswith((".localhost", ".local", ".internal")):
            continue
        if norm not in seen:
            seen.add(norm)
            domains.append(norm)
    return tuple(domains)
