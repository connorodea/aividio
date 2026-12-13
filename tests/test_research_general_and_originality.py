"""Hermetic TDD suite for general web/feed research sources, claim linking, and originality checks (VS-12-005).

All HTTP traffic uses `httpx.MockTransport` and all DNS lookups use deterministic fake resolvers;
no test makes live network or system DNS calls.
"""

from __future__ import annotations

import hashlib
import socket
from datetime import UTC, datetime

import httpx
import pytest

import video_studio.research as research
from video_studio.providers.base import ProviderError

FIXED_NOW = datetime(2026, 11, 11, 3, 0, 0, tzinfo=UTC)


def _clock() -> datetime:
    return FIXED_NOW


def _public_resolver(ip: str = "93.184.216.34"):
    def _resolve(host: str, port: int):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    return _resolve


def _host_map_resolver(mapping: dict[str, list[str]]):
    def _resolve(host: str, port: int):
        ips = mapping.get(host.lower().rstrip("."))
        if ips is None:
            raise socket.gaierror(socket.EAI_NONAME, f"unmapped host {host}")
        out = []
        for ip in ips:
            family = socket.AF_INET6 if ":" in ip else socket.AF_INET
            out.append((family, socket.SOCK_STREAM, 6, "", (ip, port)))
        return out

    return _resolve


# ---------------------------------------------------------------------------
# 1. DNS / IP SSRF Guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "blocked_ip",
    [
        "127.0.0.1",
        "127.255.255.254",
        "::1",
        "::ffff:127.0.0.1",
        "::ffff:169.254.169.254",
        "10.0.0.1",
        "172.16.5.4",
        "192.168.1.1",
        "169.254.169.254",
        "fe80::1",
        "100.64.0.1",
        "100.127.255.254",
        "0.0.0.0",  # noqa: S104 - testing SSRF rejection of unspecified IPv4 address
        "224.0.0.1",
        "198.18.0.1",
    ],
)
def test_ssrf_guard_blocks_non_global_ips(blocked_ip: str) -> None:
    resolver = _host_map_resolver({"news.example.com": [blocked_ip]})
    with pytest.raises(research.SSRFBlockedError) as exc_info:
        research.validate_public_address("news.example.com", 443, resolver=resolver)
    assert isinstance(exc_info.value, ProviderError)
    assert exc_info.value.retryable is False


def test_ssrf_guard_blocks_mixed_public_and_private_dns_rrset() -> None:
    resolver = _host_map_resolver({"dual.example.com": ["93.184.216.34", "10.0.0.8"]})
    with pytest.raises(research.SSRFBlockedError):
        research.validate_public_address("dual.example.com", 443, resolver=resolver)


def test_ssrf_guard_allows_global_unicast_ipv4_and_ipv6() -> None:
    resolver = _host_map_resolver({"news.example.com": ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"]})
    resolved = research.validate_public_address("news.example.com", 443, resolver=resolver)
    assert resolved == ("93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946")


# ---------------------------------------------------------------------------
# 2. Scheme, Credentials & Exact/Subdomain Allowlist
# ---------------------------------------------------------------------------


def test_domain_allowlist_matches_exact_and_subdomain_without_suffix_spoofing() -> None:
    allowed = ("reuters.com", "apnews.com")
    assert research.is_domain_allowed("reuters.com", allowed) is True
    assert research.is_domain_allowed("feeds.reuters.com", allowed) is True
    assert research.is_domain_allowed("FEEDS.REUTERS.COM.", allowed) is True
    assert research.is_domain_allowed("apnews.com", allowed) is True

    assert research.is_domain_allowed("evilreuters.com", allowed) is False
    assert research.is_domain_allowed("evil-reuters.com", allowed) is False
    assert research.is_domain_allowed("reuters.com.evil.org", allowed) is False
    assert research.is_domain_allowed("127.0.0.1", allowed) is False
    assert research.is_domain_allowed("", allowed) is False


def test_policy_validation_rejects_invalid_domains_or_timeouts() -> None:
    with pytest.raises(ValueError):
        research.SourceFetchPolicy(allowed_domains=())
    with pytest.raises(ValueError):
        research.SourceFetchPolicy(allowed_domains="reuters.com")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        research.SourceFetchPolicy(allowed_domains=("reuters.com",), timeout_s=0.0)
    with pytest.raises(ValueError):
        research.SourceFetchPolicy(allowed_domains=("reuters.com",), timeout_s=31.0)
    with pytest.raises(ValueError):
        research.SourceFetchPolicy(allowed_domains=("reuters.com",), max_bytes=0)


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "ftp://reuters.com/pub/report.txt",
        "gopher://reuters.com/1",
        "data:text/html,<h1>hello</h1>",
        "http://reuters.com/world/story",
        "https://user:secret@reuters.com/world/story",
        "https://evilreuters.com/world/story",
        "https://reuters.com.attacker.example/world/story",
        "https://169.254.169.254/latest/meta-data/",
    ],
)
def test_web_adapter_blocks_disallowed_schemes_credentials_and_hosts_before_network(bad_url: str) -> None:
    called = False

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, text="<html><title>x</title><body>x</body></html>")

    policy = research.SourceFetchPolicy(allowed_domains=("reuters.com",), allow_http=False)
    adapter = research.ApprovedWebPageAdapter(
        policy,
        transport=httpx.MockTransport(_handler),
        resolver=_public_resolver(),
        clock=_clock,
    )
    with pytest.raises(research.SSRFBlockedError):
        adapter.fetch(bad_url)
    assert called is False


def test_web_adapter_allows_http_only_when_explicitly_enabled() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text="<html><head><title>Local Fixture</title></head><body>Fixture text.</body></html>",
        )

    policy = research.SourceFetchPolicy(allowed_domains=("fixture.example.test",), allow_http=True)
    adapter = research.ApprovedWebPageAdapter(
        policy,
        transport=httpx.MockTransport(_handler),
        resolver=_public_resolver(),
        clock=_clock,
    )
    doc = adapter.fetch("http://fixture.example.test/item")
    assert doc.title == "Local Fixture"
    assert doc.body == "Fixture text."


# ---------------------------------------------------------------------------
# 3. Redirect-Hop Re-Validation
# ---------------------------------------------------------------------------


def test_redirect_to_metadata_ip_is_blocked_before_following() -> None:
    seen_urls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if str(request.url) == "https://news.example.com/a":
            return httpx.Response(302, headers={"Location": "https://169.254.169.254/latest/meta-data/"})
        raise AssertionError(f"must never issue request to {request.url}")

    policy = research.SourceFetchPolicy(allowed_domains=("news.example.com", "169.254.169.254"))
    adapter = research.ApprovedWebPageAdapter(
        policy,
        transport=httpx.MockTransport(_handler),
        resolver=_host_map_resolver({"news.example.com": ["93.184.216.34"]}),
        clock=_clock,
    )
    with pytest.raises(research.SSRFBlockedError):
        adapter.fetch("https://news.example.com/a")
    assert seen_urls == ["https://news.example.com/a"]


def test_redirect_to_unapproved_domain_is_blocked_before_following() -> None:
    seen_urls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return httpx.Response(301, headers={"Location": "https://other.example.org/b"})

    policy = research.SourceFetchPolicy(allowed_domains=("news.example.com",))
    adapter = research.ApprovedWebPageAdapter(
        policy,
        transport=httpx.MockTransport(_handler),
        resolver=_host_map_resolver({"news.example.com": ["93.184.216.34"], "other.example.org": ["93.184.216.35"]}),
        clock=_clock,
    )
    with pytest.raises(research.SSRFBlockedError):
        adapter.fetch("https://news.example.com/a")
    assert seen_urls == ["https://news.example.com/a"]


def test_redirect_chain_exceeding_max_redirects_is_blocked() -> None:
    hops = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal hops
        hops += 1
        return httpx.Response(302, headers={"Location": f"https://news.example.com/step-{hops}"})

    policy = research.SourceFetchPolicy(allowed_domains=("news.example.com",), max_redirects=3)
    adapter = research.ApprovedWebPageAdapter(
        policy,
        transport=httpx.MockTransport(_handler),
        resolver=_public_resolver(),
        clock=_clock,
    )
    with pytest.raises(research.SourceFetchLimitError):
        adapter.fetch("https://news.example.com/start")
    assert hops == 4  # initial + 3 redirects, 4th redirect rejected before a 5th request


def test_valid_redirect_within_allowlist_and_public_ip_succeeds() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://reuters.com/short":
            return httpx.Response(302, headers={"Location": "https://www.reuters.com/markets/report"})
        return httpx.Response(200, text="<html><title>Markets Report</title><body>Rates held steady.</body></html>")

    policy = research.SourceFetchPolicy(allowed_domains=("reuters.com",))
    adapter = research.ApprovedWebPageAdapter(
        policy,
        transport=httpx.MockTransport(_handler),
        resolver=_public_resolver(),
        clock=_clock,
    )
    doc = adapter.fetch("https://reuters.com/short")
    assert doc.url == "https://www.reuters.com/markets/report"
    assert doc.title == "Markets Report"
    assert doc.body == "Rates held steady."


# ---------------------------------------------------------------------------
# 4. Streaming `max_bytes` Cap & Timeout Handling
# ---------------------------------------------------------------------------


def test_streaming_max_bytes_aborts_on_content_length_and_chunked_overflow() -> None:
    policy = research.SourceFetchPolicy(allowed_domains=("news.example.com",), max_bytes=256)

    def _cl_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Length": "1024"}, content=b"x" * 1024)

    adapter_cl = research.ApprovedWebPageAdapter(
        policy,
        transport=httpx.MockTransport(_cl_handler),
        resolver=_public_resolver(),
        clock=_clock,
    )
    with pytest.raises(research.SourceFetchLimitError):
        adapter_cl.fetch("https://news.example.com/large-header")

    chunks_read = 0

    class _InfiniteStream(httpx.SyncByteStream):
        def __iter__(self):
            nonlocal chunks_read
            for _ in range(50):
                chunks_read += 1
                yield b"a" * 100

    def _chunk_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_InfiniteStream())

    adapter_stream = research.ApprovedWebPageAdapter(
        policy,
        transport=httpx.MockTransport(_chunk_handler),
        resolver=_public_resolver(),
        clock=_clock,
    )
    with pytest.raises(research.SourceFetchLimitError):
        adapter_stream.fetch("https://news.example.com/chunked")
    assert chunks_read == 3  # 300 bytes > 256 max_bytes -> aborted immediately without reading remaining 47 chunks!


@pytest.mark.parametrize("exc_cls", [httpx.ReadTimeout, httpx.ConnectTimeout])
def test_timeout_raises_deterministic_provider_error(exc_cls: type[httpx.TimeoutException]) -> None:
    def _timeout_handler(request: httpx.Request) -> httpx.Response:
        raise exc_cls("simulated timeout", request=request)

    policy = research.SourceFetchPolicy(allowed_domains=("news.example.com",), timeout_s=5.0)
    adapter = research.ApprovedWebPageAdapter(
        policy,
        transport=httpx.MockTransport(_timeout_handler),
        resolver=_public_resolver(),
        clock=_clock,
    )
    with pytest.raises(ProviderError) as exc_info:
        adapter.fetch("https://news.example.com/slow")
    assert exc_info.value.retryable is True


# ---------------------------------------------------------------------------
# 5. ApprovedWebPageAdapter HTML Cleaning & Checksum
# ---------------------------------------------------------------------------


def test_web_page_adapter_strips_scripts_styles_noscript_and_computes_sha256() -> None:
    html = """
    <!doctype html>
    <html>
      <head>
        <title>  Grid   Battery   Breakthrough  </title>
        <style>.hidden { display: none; }</style>
        <script>window.__SECRET = "never-include-me";</script>
      </head>
      <body>
        <noscript>Enable JavaScript to view ads.</noscript>
        <template><p>Template boilerplate</p></template>
        <article>
          <h1>Iron-Air Storage Trial</h1>
          <p>Utility regulators approved a 100-hour iron-air pilot in Minnesota.</p>
          <p>Round-trip efficiency measured 46 percent across winter discharge cycles.</p>
        </article>
      </body>
    </html>
    """

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=html)

    policy = research.SourceFetchPolicy(allowed_domains=("energy.example.com",))
    adapter = research.ApprovedWebPageAdapter(
        policy,
        transport=httpx.MockTransport(_handler),
        resolver=_public_resolver(),
        clock=_clock,
    )
    doc = adapter.fetch("https://energy.example.com/2026/iron-air", source_id="web-iron-air")
    assert doc.source_id == "web-iron-air"
    assert doc.kind == "web_page"
    assert doc.title == "Grid Battery Breakthrough"
    assert "never-include-me" not in doc.body
    assert "display: none" not in doc.body
    assert "Enable JavaScript" not in doc.body
    assert "Template boilerplate" not in doc.body
    assert doc.body == (
        "Iron-Air Storage Trial "
        "Utility regulators approved a 100-hour iron-air pilot in Minnesota. "
        "Round-trip efficiency measured 46 percent across winter discharge cycles."
    )
    assert doc.content_sha256 == hashlib.sha256(doc.body.encode("utf-8")).hexdigest()
    assert doc.fetched_at == "2026-11-11T03:00:00Z"


# ---------------------------------------------------------------------------
# 6. ApprovedFeedAdapter XXE Rejection & RSS 2.0 + Atom Parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "unsafe_xml",
    [
        '<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><rss><channel/></rss>',
        '<?xml version="1.0"?><!doctype feed SYSTEM "http://evil.example/x.dtd"><feed/>',
        '<?xml version="1.0"?><rss><!ENTITY lol "lol"><channel/></rss>',
    ],
)
def test_feed_adapter_rejects_doctype_and_entity_declarations(unsafe_xml: str) -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=unsafe_xml)

    policy = research.SourceFetchPolicy(allowed_domains=("feeds.example.com",))
    adapter = research.ApprovedFeedAdapter(
        policy,
        transport=httpx.MockTransport(_handler),
        resolver=_public_resolver(),
        clock=_clock,
    )
    with pytest.raises(research.UnsafeXmlError):
        adapter.fetch("https://feeds.example.com/rss.xml")


def test_feed_adapter_parses_rss2_and_atom_and_validates_entry_links() -> None:
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <title>Science Dispatch</title>
        <item>
          <guid>rss-item-1</guid>
          <title> Geothermal Drilling Hits 5 Kilometers </title>
          <link>https://feeds.example.com/articles/geothermal-5km</link>
          <pubDate>Tue, 10 Nov 2026 12:00:00 GMT</pubDate>
          <description><![CDATA[<p>Polycrystalline diamond bits doubled penetration rates
          in granite.</p><script>bad()</script>]]></description>
        </item>
      </channel>
    </rss>
    """

    atom_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <title>Engineering Feed</title>
      <entry>
        <id>tag:example.com,2026:atom-1</id>
        <title>Subsea HVDC Cable Inspection</title>
        <link rel="alternate" href="https://sub.example.com/posts/hvdc-cable"/>
        <published>2026-11-10T18:30:00Z</published>
        <summary type="html">&lt;p&gt;Autonomous ROV sensors mapped 320 kilometers
        of North Sea interconnector.&lt;/p&gt;</summary>
      </entry>
    </feed>
    """

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/rss.xml"):
            return httpx.Response(200, text=rss_xml)
        return httpx.Response(200, text=atom_xml)

    policy = research.SourceFetchPolicy(allowed_domains=("example.com",))
    adapter = research.ApprovedFeedAdapter(
        policy,
        transport=httpx.MockTransport(_handler),
        resolver=_public_resolver(),
        clock=_clock,
    )

    rss_docs = adapter.fetch("https://feeds.example.com/rss.xml")
    assert len(rss_docs) == 1
    assert rss_docs[0].kind == "feed_entry"
    assert rss_docs[0].title == "Geothermal Drilling Hits 5 Kilometers"
    assert rss_docs[0].url == "https://feeds.example.com/articles/geothermal-5km"
    assert rss_docs[0].body == "Polycrystalline diamond bits doubled penetration rates in granite."
    assert rss_docs[0].published_at == "Tue, 10 Nov 2026 12:00:00 GMT"
    assert rss_docs[0].content_sha256 == hashlib.sha256(rss_docs[0].body.encode("utf-8")).hexdigest()

    atom_docs = adapter.fetch("https://feeds.example.com/atom.xml")
    assert len(atom_docs) == 1
    assert atom_docs[0].kind == "feed_entry"
    assert atom_docs[0].title == "Subsea HVDC Cable Inspection"
    assert atom_docs[0].url == "https://sub.example.com/posts/hvdc-cable"
    assert atom_docs[0].body == "Autonomous ROV sensors mapped 320 kilometers of North Sea interconnector."
    assert atom_docs[0].published_at == "2026-11-10T18:30:00Z"


def test_feed_adapter_rejects_entry_link_pointing_outside_allowed_domains() -> None:
    bad_rss = """<?xml version="1.0"?>
    <rss version="2.0">
      <channel>
        <item>
          <title>Off-domain trap</title>
          <link>https://attacker.evil.org/phish</link>
          <description>Some summary text.</description>
        </item>
      </channel>
    </rss>
    """
    policy = research.SourceFetchPolicy(allowed_domains=("feeds.example.com",))
    adapter = research.ApprovedFeedAdapter(
        policy,
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text=bad_rss)),
        resolver=_public_resolver(),
        clock=_clock,
    )
    with pytest.raises(research.SSRFBlockedError):
        adapter.fetch("https://feeds.example.com/rss.xml")


# ---------------------------------------------------------------------------
# 7. Deterministic Claim-to-Source Linker
# ---------------------------------------------------------------------------


def _sample_source_doc() -> research.SourceDocument:
    body = (
        "Utility regulators approved a 100-hour iron-air pilot in Minnesota. "
        "Round-trip efficiency measured 46 percent across winter discharge cycles."
    )
    return research.SourceDocument(
        source_id="src-iron-1",
        url="https://energy.example.com/2026/iron-air",
        title="Iron-Air Storage Trial",
        body=body,
        content_sha256=hashlib.sha256(body.encode("utf-8")).hexdigest(),
        fetched_at="2026-11-11T03:00:00Z",
        kind="web_page",
    )


def test_verify_claim_links_accepts_verbatim_whitespace_normalized_quotes() -> None:
    src = _sample_source_doc()
    claims = [
        research.ClaimInput(
            claim_text="Minnesota approved a 100-hour iron-air storage pilot.",
            source_id="src-iron-1",
            excerpt="approved a   100-hour\niron-air pilot in Minnesota.",
            content_sha256=src.content_sha256,
        ),
        research.ClaimInput(
            claim_text="Winter discharge round-trip efficiency was 46 percent.",
            source_id="src-iron-1",
            excerpt="Round-trip efficiency measured 46 percent across winter discharge cycles.",
        ),
    ]
    audit = research.verify_claim_links(claims, [src], strict=True)
    assert audit.passed is True
    assert len(audit.rejected_claims) == 0
    assert len(audit.verified_links) == 2
    first = audit.verified_links[0]
    assert first.source_id == "src-iron-1"
    assert first.url == "https://energy.example.com/2026/iron-air"
    assert first.excerpt == "approved a 100-hour iron-air pilot in Minnesota."
    assert first.content_sha256 == src.content_sha256
    assert first.retrieved_at == "2026-11-11T03:00:00Z"
    assert first.fetched_at == "2026-11-11T03:00:00Z"


def test_verify_claim_links_rejects_uncited_unknown_tampered_and_hallucinated_quotes() -> None:
    src = _sample_source_doc()
    bad_claims = [
        research.ClaimInput(
            claim_text="Uncited claim with empty source.",
            source_id="",
            excerpt="approved a 100-hour iron-air pilot",
        ),
        research.ClaimInput(
            claim_text="Claim pointing to missing source.",
            source_id="src-missing",
            excerpt="approved a 100-hour iron-air pilot",
        ),
        research.ClaimInput(
            claim_text="Claim with mismatched checksum.",
            source_id="src-iron-1",
            excerpt="approved a 100-hour iron-air pilot",
            content_sha256="0" * 64,
        ),
        research.ClaimInput(
            claim_text="Claim with hallucinated quote.",
            source_id="src-iron-1",
            excerpt="Round-trip efficiency measured 88 percent in Arizona.",
        ),
    ]
    audit = research.verify_claim_links(bad_claims, [src], strict=False)
    assert audit.passed is False
    assert len(audit.verified_links) == 0
    assert len(audit.rejected_claims) == 4

    with pytest.raises(research.ClaimVerificationError) as exc_info:
        research.verify_claim_links(bad_claims, [src], strict=True)
    assert isinstance(exc_info.value, ValueError)
    assert isinstance(exc_info.value, ProviderError)


# ---------------------------------------------------------------------------
# 8. Originality & Channel History Repetition Guard
# ---------------------------------------------------------------------------


def _prior_history() -> list[research.ChannelHistoryEntry]:
    return [
        research.ChannelHistoryEntry(
            video_id="vid-001",
            title="Why Solid-State Batteries Keep Missing Production Deadlines",
            hook="Automakers promised solid-state EVs by 2020, yet mass production keeps slipping.",
            script_body=(
                "Automakers promised solid-state EVs by 2020, yet mass production keeps slipping. "
                "Ceramic separators crack under fast charging when lithium dendrites form along grain boundaries. "
                "Dry-room manufacturing lines also struggle to press sulfide electrolytes at uniform pressure. "
                "Pilot lines now target small luxury fleet deliveries before scaling to affordable commuters."
            ),
            claims=(
                "Ceramic separators crack when lithium dendrites form along grain boundaries",
                "Pilot lines target small luxury fleet deliveries before mass-market scaling",
            ),
            published_at="2026-10-01T12:00:00Z",
        )
    ]


def test_check_originality_passes_fresh_grounded_script() -> None:
    src = _sample_source_doc()
    report = research.check_originality(
        title="How Minnesota's 100-Hour Iron-Air Grid Battery Bridges Winter Wind Lulls",
        hook="Multi-day winter wind droughts force utilities to keep expensive peaker plants on standby.",
        script_body=(
            "Multi-day winter wind droughts force utilities to keep expensive peaker plants on standby. "
            "In Minnesota, utility regulators greenlit a multi-day iron-air storage installation built to discharge "
            "steadily over four full days. Instead of chasing high round-trip numbers like lithium packs, reversible "
            "rusting trades efficiency — clocking forty-six percent in winter testing — for ultra-low storage cost per "
            "kilowatt-hour."
        ),
        claims=(
            "Minnesota utility regulators approved a 100-hour iron-air storage pilot",
            "Winter discharge testing recorded 46 percent round-trip efficiency",
        ),
        history=_prior_history(),
        sources=[src],
    )
    assert report.passed is True
    assert report.reasons == ()
    assert report.matched_video_ids == ()
    assert report.overlapping_claims == ()
    assert report.max_source_containment <= 0.55


def test_check_originality_flags_near_duplicate_title() -> None:
    report = research.check_originality(
        title="Why Solid-State Batteries Still Keep Missing Production Deadlines",
        hook="Battery factories face a completely new supply-chain bottleneck this winter.",
        script_body=(
            "Battery factories face a completely new supply-chain bottleneck this winter. "
            "High-purity precursor refining requires custom rotary kilns that take three years to commission. "
            "Cell makers are redesigning stack tooling to tolerate wider thickness tolerances on early runs."
        ),
        claims=("Precursor refining kilns take three years to commission",),
        history=_prior_history(),
    )
    assert report.passed is False
    assert "vid-001" in report.matched_video_ids
    assert report.max_title_similarity > 0.65
    assert any("title" in r.lower() for r in report.reasons)


def test_check_originality_flags_recycled_opening_hook() -> None:
    report = research.check_originality(
        title="Inside Next-Generation Anode Manufacturing",
        hook="Automakers promised solid-state EVs by 2020, yet mass production still keeps slipping.",
        script_body=(
            "Silicon-carbon composite anodes expand during charging cycles unless buffered by porous scaffolds. "
            "New chemical vapor deposition reactors coat graphite granules in continuous atmospheric ovens."
        ),
        claims=("Silicon-carbon anodes use porous scaffolds to buffer expansion",),
        history=_prior_history(),
    )
    assert report.passed is False
    assert "vid-001" in report.matched_video_ids
    assert report.max_hook_similarity > 0.60
    assert any("hook" in r.lower() for r in report.reasons)


def test_check_originality_flags_high_script_shingle_overlap_and_short_text_fallback() -> None:
    report = research.check_originality(
        title="EV Battery Manufacturing Update",
        hook="Here is where experimental cell lines stand right now.",
        script_body=(
            "Ceramic separators crack under fast charging when lithium dendrites form along grain boundaries. "
            "Dry-room manufacturing lines also struggle to press sulfide electrolytes at uniform pressure. "
            "Pilot lines now target small luxury fleet deliveries before scaling to affordable commuters."
        ),
        history=_prior_history(),
    )
    assert report.passed is False
    assert "vid-001" in report.matched_video_ids
    assert report.max_script_similarity > 0.35
    assert any("script" in r.lower() for r in report.reasons)

    short_hist = [
        research.ChannelHistoryEntry(
            video_id="vid-short",
            title="Alpha",
            hook="One",
            script_body="Grid storage saves wind",
        )
    ]
    short_report = research.check_originality(
        title="Beta Topic",
        hook="Different opening",
        script_body="Grid storage saves",
        history=short_hist,
    )
    assert short_report.passed is False
    assert "vid-short" in short_report.matched_video_ids


def test_check_originality_flags_excessive_claim_repetition() -> None:
    report = research.check_originality(
        title="How Luxury Fleets Test Experimental EV Packs",
        hook="Small commercial rollouts reveal cell failure modes long before mass production.",
        script_body=(
            "Small commercial rollouts reveal cell failure modes long before mass production. "
            "Engineers instrument fleet packs with acoustic transducers to spot internal delamination early."
        ),
        claims=(
            "Ceramic separators crack when lithium dendrites form along grain boundaries",
            "Pilot lines target small luxury fleet deliveries before mass-market scaling",
            "Acoustic transducers detect internal cell delamination early",
        ),
        history=_prior_history(),
    )
    assert report.passed is False
    assert "vid-001" in report.matched_video_ids
    assert len(report.overlapping_claims) == 2
    assert any("claim" in r.lower() for r in report.reasons)


def test_check_originality_flags_verbatim_copy_from_source_document() -> None:
    src = _sample_source_doc()
    report = research.check_originality(
        title="Minnesota Approves New Iron-Air Storage Pilot",
        hook="Regulators just signed off on a multi-day grid storage test.",
        script_body=(
            "Utility regulators approved a 100-hour iron-air pilot in Minnesota. "
            "Round-trip efficiency measured 46 percent across winter discharge cycles."
        ),
        history=(),
        sources=[src],
    )
    assert report.passed is False
    assert report.max_source_containment > 0.55
    assert any("source" in r.lower() or "verbatim" in r.lower() for r in report.reasons)


def test_direct_submodule_imports_and_research_package_exports() -> None:
    from video_studio.research import general, originality

    for symbol in (
        "ApprovedFeedAdapter",
        "ApprovedWebPageAdapter",
        "ChannelHistoryEntry",
        "ClaimInput",
        "ClaimLinkAudit",
        "ClaimSourceLink",
        "ClaimVerificationError",
        "OriginalityReport",
        "OriginalityThresholds",
        "RejectedClaim",
        "ResearchSecurityError",
        "SSRFBlockedError",
        "SourceDocument",
        "SourceFetchLimitError",
        "SourceFetchPolicy",
        "UnsafeXmlError",
        "check_originality",
        "is_domain_allowed",
        "validate_public_address",
        "verify_claim_links",
    ):
        assert symbol in research.__all__
        assert hasattr(research, symbol)
    assert general.ApprovedWebPageAdapter is research.ApprovedWebPageAdapter
    assert originality.check_originality is research.check_originality


def test_allowed_domains_from_urls_deduplicates_and_filters_local() -> None:
    from video_studio.research.general import allowed_domains_from_urls

    domains = allowed_domains_from_urls(
        [
            "https://Reuters.com/world/news",
            "https://reuters.com/tech",
            "https://feeds.apnews.com/rss",
            "http://localhost:8000/bad",
            "https://meta.internal/x",
            "",
        ]
    )
    assert domains == ("reuters.com", "feeds.apnews.com")


def test_history_entries_from_jobs_extracts_script_hook_and_claims() -> None:
    from types import SimpleNamespace

    from video_studio.research.originality import history_entries_from_jobs

    job = SimpleNamespace(
        id="job-42",
        topic="How geothermal heating works",
        options={"script": "Hot volcanic water melts snow. Engineers pipe return water under streets."},
        result={"research": {"claims": [{"text": "Geothermal loops heat 90 percent of homes."}]}},
        created_at=datetime(2026, 12, 1, tzinfo=UTC),
    )
    entries = history_entries_from_jobs([job])
    assert len(entries) == 1
    assert entries[0].video_id == "job-42"
    assert entries[0].hook == "Hot volcanic water melts snow."
    assert entries[0].claims == ("Geothermal loops heat 90 percent of homes.",)
