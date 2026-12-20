"""Integration tests for general research sources, claim verification, originality, and GraphQL parity (VS-12-005).

Runs against the real FastAPI app and Postgres DB with mocked outbound HTTP/DNS (zero live network calls).
"""

from __future__ import annotations

import socket
import uuid

import httpx
import pytest

import video_studio.api  # noqa: F401
from video_studio import research_api
from video_studio.db import Job, JobStatus, session_scope
from video_studio.research.general import compute_content_sha256

pytestmark = pytest.mark.db


def _public_resolver(host: str, port: int):
    if host == "private.example.com":
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.15", port))]
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


def _tenant(make_tenant, label: str):
    return make_tenant(f"res-{label}-{uuid.uuid4().hex[:8]}")


@pytest.fixture(autouse=True)
def _no_enqueue(monkeypatch):
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)


def test_fetch_webpage_and_feed_with_ssrf_size_redirect_timeout_limits(client, make_tenant, monkeypatch):
    _, auth_a = _tenant(make_tenant, "fetch-a")
    _, auth_b = _tenant(make_tenant, "fetch-b")

    html_body = (
        "<html><head><title>Ocean Currents Report</title><script>evil()</script></head>"
        "<body><p>Atlantic currents transport 17 million cubic meters per second.</p>"
        "<p>Deep water warming accelerated by 0.04 degrees Celsius per decade.</p></body></html>"
    )
    rss_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<rss version='2.0'><channel><title>Science Feed</title>"
        "<item><title>Glacier Melt Update</title>"
        "<link>https://news.example.com/glacier-2026</link>"
        "<description>Antarctic shelves lost 150 billion tons of ice annually.</description>"
        "<pubDate>Tue, 01 Dec 2026 00:00:00 GMT</pubDate></item>"
        "</channel></rss>"
    )
    xxe_xml = '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><rss></rss>'

    def transport_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://news.example.com/article":
            return httpx.Response(200, text=html_body, headers={"Content-Type": "text/html"})
        if url == "https://news.example.com/feed.xml":
            return httpx.Response(200, text=rss_xml, headers={"Content-Type": "application/rss+xml"})
        if url == "https://news.example.com/xxe.xml":
            return httpx.Response(200, text=xxe_xml, headers={"Content-Type": "application/xml"})
        if url == "https://news.example.com/huge":
            return httpx.Response(200, content=b"x" * 5000, headers={"Content-Length": "5000"})
        if url == "https://news.example.com/hop1":
            return httpx.Response(302, headers={"Location": "https://news.example.com/hop2"})
        if url == "https://news.example.com/hop2":
            return httpx.Response(302, headers={"Location": "https://news.example.com/article"})
        if url == "https://news.example.com/ssrf-redirect":
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data/"})
        if url == "https://news.example.com/slow":
            raise httpx.ReadTimeout("timed out")
        return httpx.Response(404)

    monkeypatch.setattr(research_api, "_HTTP_TRANSPORT", httpx.MockTransport(transport_handler))
    monkeypatch.setattr(research_api, "_DNS_RESOLVER", _public_resolver)

    # Create a channel profile for Tenant A with approved research_sources URLs
    ch_resp = client.post(
        "/v1/channels",
        json={
            "slug": f"sci-{uuid.uuid4().hex[:8]}",
            "name": "Science Channel",
            "config": {"research_sources": ["https://news.example.com/feed.xml"]},
        },
        headers=auth_a,
    )
    assert ch_resp.status_code == 201, ch_resp.text
    channel_id = ch_resp.json()["id"]

    # 1. Fetch approved web page inheriting domain allowlist from channel profile
    r = client.post(
        "/v1/research/sources/fetch",
        json={
            "url": "https://news.example.com/article",
            "kind": "web_page",
            "channel_id": channel_id,
            "source_id": "src-ocean-1",
        },
        headers=auth_a,
    )
    assert r.status_code == 201, r.text
    payload = r.json()
    assert payload["count"] == 1
    src = payload["sources"][0]
    assert src["source_id"] == "src-ocean-1"
    assert src["title"] == "Ocean Currents Report"
    assert len(src["content_sha256"]) == 64

    # 2. Fetch approved RSS feed
    r_feed = client.post(
        "/v1/research/sources/fetch",
        json={
            "url": "https://news.example.com/feed.xml",
            "kind": "feed",
            "allowed_domains": ["example.com"],
            "channel_id": channel_id,
        },
        headers=auth_a,
    )
    assert r_feed.status_code == 201, r_feed.text
    assert r_feed.json()["count"] == 1
    assert r_feed.json()["sources"][0]["kind"] == "feed_entry"

    # 3. SSRF, unapproved host, HTTP scheme, private DNS, redirect-to-metadata, size, redirect count, XXE, timeout
    assert (
        client.post(
            "/v1/research/sources/fetch",
            json={"url": "https://169.254.169.254/latest", "allowed_domains": ["169.254.169.254"]},
            headers=auth_a,
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/research/sources/fetch",
            json={"url": "http://news.example.com/article", "allowed_domains": ["example.com"]},
            headers=auth_a,
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/research/sources/fetch",
            json={"url": "https://evil.org/page", "allowed_domains": ["example.com"]},
            headers=auth_a,
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/research/sources/fetch",
            json={"url": "https://private.example.com/secret", "allowed_domains": ["example.com"]},
            headers=auth_a,
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/research/sources/fetch",
            json={"url": "https://news.example.com/ssrf-redirect", "allowed_domains": ["example.com"]},
            headers=auth_a,
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/research/sources/fetch",
            json={"url": "https://news.example.com/huge", "allowed_domains": ["example.com"], "max_bytes": 1024},
            headers=auth_a,
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/research/sources/fetch",
            json={"url": "https://news.example.com/hop1", "allowed_domains": ["example.com"], "max_redirects": 1},
            headers=auth_a,
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/research/sources/fetch",
            json={"url": "https://news.example.com/xxe.xml", "kind": "feed", "allowed_domains": ["example.com"]},
            headers=auth_a,
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/research/sources/fetch",
            json={"url": "https://news.example.com/slow", "allowed_domains": ["example.com"], "timeout_s": 1.0},
            headers=auth_a,
        ).status_code
        == 504
    )

    # 4. Strict tenant isolation: Tenant B gets 404 on A's sources and channel_id
    assert client.get("/v1/research/sources", headers=auth_b).json() == []
    assert client.get(f"/v1/research/sources/{src['id']}", headers=auth_b).status_code == 404
    assert client.get("/v1/research/sources/src-ocean-1", headers=auth_b).status_code == 404
    assert client.delete("/v1/research/sources/src-ocean-1", headers=auth_b).status_code == 404
    assert (
        client.post(
            "/v1/research/sources/fetch",
            json={"url": "https://news.example.com/article", "channel_id": channel_id},
            headers=auth_b,
        ).status_code
        == 404
    )

    # Tenant A can inspect full body (script stripped) and delete cleanly
    detail = client.get("/v1/research/sources/src-ocean-1", headers=auth_a)
    assert detail.status_code == 200
    assert "evil()" not in detail.json()["body"]
    assert "17 million cubic meters" in detail.json()["body"]


def test_claim_verification_and_originality_against_channel_history_and_graphql(client, make_tenant, monkeypatch):
    tenant_a, auth_a = _tenant(make_tenant, "claims-a")
    _, auth_b = _tenant(make_tenant, "claims-b")

    article_html = (
        "<html><head><title>Solar Storage Breakthrough</title></head>"
        "<body><p>Grid battery installations grew by 82 percent in 2025 across North America.</p>"
        "<p>Lithium iron phosphate cells accounted for 68 percent of utility deployments.</p></body></html>"
    )

    monkeypatch.setattr(
        research_api,
        "_HTTP_TRANSPORT",
        httpx.MockTransport(lambda _r: httpx.Response(200, text=article_html)),
    )
    monkeypatch.setattr(research_api, "_DNS_RESOLVER", _public_resolver)

    ch = client.post(
        "/v1/channels",
        json={
            "slug": f"energy-{uuid.uuid4().hex[:8]}",
            "name": "Energy Brief",
            "config": {"research_sources": ["https://energy.example.com/report"]},
        },
        headers=auth_a,
    )
    assert ch.status_code == 201
    channel_id = ch.json()["id"]

    fetched = client.post(
        "/v1/research/sources/fetch",
        json={
            "url": "https://energy.example.com/report",
            "channel_id": channel_id,
            "source_id": "src-solar-1",
        },
        headers=auth_a,
    )
    assert fetched.status_code == 201
    src = fetched.json()["sources"][0]
    sha = src["content_sha256"]

    # 1. Valid claim verification returns excerpt, checksum, and retrieval time
    ok_verify = client.post(
        "/v1/research/claims/verify",
        json={
            "claims": [
                {
                    "claim_text": "North American grid battery deployments grew 82% in 2025.",
                    "source_id": "src-solar-1",
                    "excerpt": "Grid battery installations grew by 82 percent in 2025 across North America.",
                    "content_sha256": sha,
                }
            ],
            "strict": True,
        },
        headers=auth_a,
    )
    assert ok_verify.status_code == 200, ok_verify.text
    audit = ok_verify.json()
    assert audit["passed"] is True
    assert audit["verified_count"] == 1
    assert audit["verified_links"][0]["content_sha256"] == sha
    assert audit["verified_links"][0]["url"] == "https://energy.example.com/report"
    assert audit["verified_links"][0]["retrieved_at"]

    # 2. Unsupported claim is flagged (non-strict) and rejected with 422 (strict)
    bad_payload = {
        "claims": [
            {
                "claim_text": "Batteries dropped to zero cost.",
                "source_id": "src-solar-1",
                "excerpt": "zero cost forever",
            },
            {"claim_text": "Uncited claim.", "source_id": "", "excerpt": ""},
        ],
        "strict": False,
    }
    flagged = client.post("/v1/research/claims/verify", json=bad_payload, headers=auth_a)
    assert flagged.status_code == 200
    assert flagged.json()["passed"] is False
    assert flagged.json()["rejected_count"] == 2

    strict_rej = client.post("/v1/research/claims/verify", json={**bad_payload, "strict": True}, headers=auth_a)
    assert strict_rej.status_code == 422

    # Tenant B cannot cite Tenant A's stored source
    cross_tenant = client.post(
        "/v1/research/claims/verify",
        json={
            "claims": [
                {
                    "claim_text": "Stolen citation",
                    "source_id": "src-solar-1",
                    "excerpt": "Grid battery installations grew by 82 percent in 2025 across North America.",
                }
            ]
        },
        headers=auth_b,
    )
    assert cross_tenant.status_code == 200
    assert cross_tenant.json()["passed"] is False
    assert "unknown source_id" in cross_tenant.json()["rejected_claims"][0]["reason"]

    # 3. Seed a prior Job on Tenant A's channel to test real channel-history repetition detection
    prior_script = (
        "Why utility batteries are transforming the power grid. "
        "Grid battery installations surged rapidly across North America in twenty twenty five "
        "while utilities shifted heavily toward lithium iron phosphate chemistry for safer storage."
    )
    with session_scope() as db:
        db.add(
            Job(
                tenant_id=uuid.UUID(tenant_a),
                channel_profile_id=uuid.UUID(channel_id),
                topic="How utility batteries transform the power grid",
                status=JobStatus.SUCCEEDED,
                options={"script": prior_script},
                result={
                    "research": {
                        "claims": [
                            "Grid battery installations grew by 82 percent in 2025 across North America.",
                        ]
                    }
                },
            )
        )

    # Candidate repeating channel history is flagged and rejected under strict=True
    repeat_req = {
        "title": "How utility batteries transform the power grid",
        "hook": "Why utility batteries are transforming the power grid.",
        "script_body": prior_script,
        "claims": ["Grid battery installations grew by 82 percent in 2025 across North America."],
        "channel_id": channel_id,
        "source_ids": ["src-solar-1"],
        "strict": False,
    }
    rep = client.post("/v1/research/originality/check", json=repeat_req, headers=auth_a)
    assert rep.status_code == 200, rep.text
    rep_data = rep.json()
    assert rep_data["passed"] is False
    assert rep_data["history_checked_count"] == 1
    assert rep_data["sources_checked_count"] == 1
    assert len(rep_data["matched_video_ids"]) == 1
    assert rep_data["reasons"]

    assert (
        client.post("/v1/research/originality/check", json={**repeat_req, "strict": True}, headers=auth_a).status_code
        == 422
    )

    # Distinct original script passes
    fresh = client.post(
        "/v1/research/originality/check",
        json={
            "title": "Geothermal district heating beneath Reykjavik streets",
            "hook": "Sidewalks in Iceland stay snow-free without salt trucks.",
            "script_body": (
                "Municipal engineers route hot volcanic return water beneath downtown pavement "
                "using insulated cross-linked pipes that melt winter sleet continuously."
            ),
            "claims": ["Reykjavik heats most homes with geothermal district loops."],
            "channel_id": channel_id,
            "source_ids": ["src-solar-1"],
            "strict": True,
        },
        headers=auth_a,
    )
    assert fresh.status_code == 200, fresh.text
    assert fresh.json()["passed"] is True

    # Tenant B gets 404 when referencing Tenant A's channel or source_id in originality check
    assert (
        client.post(
            "/v1/research/originality/check",
            json={"title": "Test", "script_body": "Body text here.", "channel_id": channel_id},
            headers=auth_b,
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/v1/research/originality/check",
            json={"title": "Test", "script_body": "Body text here.", "source_ids": ["src-solar-1"]},
            headers=auth_b,
        ).status_code
        == 404
    )

    # 4. GraphQL parity check for Tenant A + isolation for Tenant B
    gql_list = client.post(
        "/v1/graphql",
        json={"query": "{ researchSources { sourceId title contentSha256 kind } }"},
        headers=auth_a,
    )
    assert gql_list.status_code == 200, gql_list.text
    assert gql_list.json()["data"]["researchSources"][0]["sourceId"] == "src-solar-1"

    gql_b = client.post(
        "/v1/graphql",
        json={"query": '{ researchSource(sourceRef: "src-solar-1") { sourceId } }'},
        headers=auth_b,
    )
    assert gql_b.status_code == 200
    assert gql_b.json()["errors"][0]["extensions"]["code"] == "NOT_FOUND"

    gql_del = client.post(
        "/v1/graphql",
        json={"query": 'mutation { deleteResearchSource(sourceRef: "src-solar-1") }'},
        headers=auth_a,
    )
    assert gql_del.status_code == 200, gql_del.text
    assert gql_del.json()["data"]["deleteResearchSource"] is True
    assert client.get("/v1/research/sources/src-solar-1", headers=auth_a).status_code == 404


def test_inline_source_verbatim_copy_detected_without_channel(client, make_tenant):
    _, auth = _tenant(make_tenant, "copy-guard")
    body = "Orbital debris tracking radars monitor over thirty thousand fragments larger than ten centimeters daily."
    resp = client.post(
        "/v1/research/originality/check",
        json={
            "title": "Tracking space junk",
            "hook": "Radar networks watch low Earth orbit.",
            "script_body": body,
            "sources": [
                {
                    "source_id": "inline-1",
                    "url": "https://space.example.com/debris",
                    "title": "Debris",
                    "body": body,
                    "content_sha256": compute_content_sha256(body),
                }
            ],
        },
        headers=auth,
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["passed"] is False
    assert data["max_source_containment"] == 1.0
    assert any("Verbatim source copy" in reason for reason in data["reasons"])
