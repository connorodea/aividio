"""Integration tests for Zapier, Make, and n8n REST API, webhook fan-out, GraphQL parity, and artifacts (VS-09-003).

Covers:
- Connector listing, export, validation, and local checked-in artifact parity (`integrations/`).
- REST Hook subscription CRUD (`/v1/webhooks/subscriptions*`), SSRF rejection, signing secret requirement,
  and strict 404 cross-tenant isolation across every new resource.
- Real job completion webhook fan-out (`webhooks.deliver_due`) with signed payloads (`X-VS-Signature`,
  `X-VS-Delivery`, `X-VS-Event`), mocked HTTP transport (no live third-party calls), and idempotent delivery.
- Signature verification endpoint (`POST /v1/integrations/webhooks/verify`), positive and negative.
- `GET /v1/jobs?status=succeeded` filtering for Zapier `performList` polling fallback.
- GraphQL queries and mutations (`webhookSubscriptions`, `createWebhookSubscription`, `deleteWebhookSubscription`,
  `jobs(status: ...)`), including cross-tenant 404 isolation.
"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

import httpx
import pytest

from video_studio import automation_connectors as ac
from video_studio import webhooks
from video_studio.config import get_settings
from video_studio.db import Job, JobStatus, session_scope, utcnow
from video_studio.providers import netguard
from video_studio.providers.base import ProviderError

ROOT = Path(__file__).resolve().parents[1]


def _public_dns_stub(monkeypatch, ip: str = "93.184.216.34") -> None:
    def _fake_public(host: str, port: int = 443) -> list[str]:
        lowered = (host or "").lower()
        if lowered in {"127.0.0.1", "localhost", "169.254.169.254", "::1", "10.0.0.1"} or lowered.endswith(".internal"):
            raise ProviderError("private or blocked address", retryable=False)
        return [ip]

    monkeypatch.setattr(netguard, "public_addresses", _fake_public)


def test_checked_in_integration_artifacts_are_valid_mit_and_secret_free():
    n8n_dir = ROOT / "integrations" / "n8n"
    make_file = ROOT / "integrations" / "make" / "make-custom-app.json"
    zapier_file = ROOT / "integrations" / "zapier" / "zapier-app-definition.json"

    n8n_pkg = {}
    for fname in (
        "package.json",
        "videoStudioApi.credentials.json",
        "VideoStudio.node.json",
        "VideoStudioTrigger.node.json",
    ):
        path = n8n_dir / fname
        assert path.is_file(), f"missing checked-in n8n artifact: {path}"
        n8n_pkg[fname] = json.loads(path.read_text(encoding="utf-8"))

    assert n8n_pkg["package.json"]["license"] == "MIT"
    assert make_file.is_file(), f"missing checked-in Make artifact: {make_file}"
    assert zapier_file.is_file(), f"missing checked-in Zapier artifact: {zapier_file}"

    make_app = json.loads(make_file.read_text(encoding="utf-8"))
    zapier_app = json.loads(zapier_file.read_text(encoding="utf-8"))

    result = ac.validate_connector_descriptors(
        n8n_pkg=n8n_pkg,
        make_app=make_app,
        zapier_app=zapier_app,
    )
    assert result["valid"] is True
    assert result["connectors"] == ["n8n", "make", "zapier"]

    # Ensure zero real secret prefixes leaked into checked-in JSON artifacts.
    blob = json.dumps({"n8n": n8n_pkg, "make": make_app, "zapier": zapier_app})
    assert "whsec_" not in blob
    assert "sk-" not in blob


@pytest.mark.db
def test_connector_catalog_export_and_validate_routes(client, make_tenant):
    _, auth = make_tenant(f"int-cat-{uuid.uuid4().hex[:8]}")

    r = client.get("/v1/integrations/connectors", headers=auth)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["valid"] is True
    assert [c["name"] for c in body["connectors"]] == ["zapier", "make", "n8n"]
    assert body["supported_events"] == ["job.succeeded", "job.failed", "job.canceled"]
    assert all(c["license"] == "MIT" and c["marketplace_published"] is False for c in body["connectors"])

    for conn in ("n8n", "make", "zapier"):
        exp = client.get(
            f"/v1/integrations/connectors/{conn}",
            params={"base_url": "https://studio.example.com"},
            headers=auth,
        )
        assert exp.status_code == 200, exp.text
        data = exp.json()
        assert data["connector"] == conn
        assert data["valid"] is True
        assert data["base_url"] == "https://studio.example.com"
        assert isinstance(data["descriptor"], dict)

    # Negative: unknown connector -> 404; non-HTTPS base_url -> 422
    assert client.get("/v1/integrations/connectors/unknown", headers=auth).status_code == 404
    assert (
        client.get(
            "/v1/integrations/connectors/zapier",
            params={"base_url": "http://insecure.example.com"},
            headers=auth,
        ).status_code
        == 422
    )

    val = client.post(
        "/v1/integrations/connectors/validate",
        json={"base_url": "https://studio.example.com"},
        headers=auth,
    )
    assert val.status_code == 200, val.text
    assert val.json()["valid"] is True

    bad_val = client.post(
        "/v1/integrations/connectors/validate",
        json={"base_url": "https://studio.example.com?token=secret"},
        headers=auth,
    )
    assert bad_val.status_code == 422


@pytest.mark.db
def test_subscriptions_crud_ssrf_and_strict_404_tenant_isolation(client, make_tenant, monkeypatch):
    _public_dns_stub(monkeypatch)
    _, auth_a = make_tenant(f"int-iso-a-{uuid.uuid4().hex[:8]}")
    _, auth_b = make_tenant(f"int-iso-b-{uuid.uuid4().hex[:8]}")

    # Requires signing secret first (422 without one)
    no_secret = client.post(
        "/v1/webhooks/subscriptions",
        json={"connector": "zapier", "target_url": "https://hooks.zapier.com/hooks/catch/1/2"},
        headers=auth_a,
    )
    assert no_secret.status_code == 422
    assert "signing secret" in no_secret.text.lower()

    # Create Tenant A's signing secret
    sec_resp = client.post("/v1/webhooks/secret", headers=auth_a)
    assert sec_resp.status_code == 201, sec_resp.text
    secret_a = sec_resp.json()["secret"]

    # Negative SSRF / URL shape checks -> 422
    for bad_url in (
        "http://hooks.zapier.com/hooks/catch/1/2",
        "https://user:pass@hooks.zapier.com/hooks/catch/1/2",
        "https://127.0.0.1/webhook",
        "https://169.254.169.254/latest/meta-data",
        "https://metadata.internal/hook",
    ):
        bad = client.post(
            "/v1/webhooks/subscriptions",
            json={"connector": "make", "target_url": bad_url},
            headers=auth_a,
        )
        assert bad.status_code == 422, f"expected 422 for {bad_url}, got {bad.status_code}: {bad.text}"

    # Create subscription with query token (must be stripped in returned sanitized target_url)
    created = client.post(
        "/v1/webhooks/subscriptions",
        json={
            "connector": "zapier",
            "target_url": "https://hooks.zapier.com/hooks/catch/42/abc?api_token=supersecret",
            "events": ["job.succeeded", "job.cancelled"],
        },
        headers=auth_a,
    )
    assert created.status_code == 201, created.text
    sub = created.json()
    sub_id = sub["id"]
    assert sub["connector"] == "zapier"
    assert sub["target_url"] == "https://hooks.zapier.com/hooks/catch/42/abc"
    assert "supersecret" not in json.dumps(sub)
    assert sub["events"] == ["job.succeeded", "job.canceled"]

    # Tenant B (without signing secret) gets 404 on every resource route — never 403 or 422
    for resp in (
        client.get(f"/v1/webhooks/subscriptions/{sub_id}", headers=auth_b),
        client.get(f"/v1/webhooks/subscriptions/{sub_id}/deliveries", headers=auth_b),
        client.post(f"/v1/webhooks/subscriptions/{sub_id}/test", headers=auth_b),
        client.delete(f"/v1/webhooks/subscriptions/{sub_id}", headers=auth_b),
    ):
        assert resp.status_code == 404, f"expected 404 for Tenant B, got {resp.status_code}: {resp.text}"
        assert "hooks.zapier.com" not in resp.text

    # Tenant B list returns empty (no leak)
    assert client.get("/v1/webhooks/subscriptions", headers=auth_b).json() == []

    # Even after Tenant B configures its own signing secret, cross-tenant still gets 404
    assert client.post("/v1/webhooks/secret", headers=auth_b).status_code == 201
    assert client.post(f"/v1/webhooks/subscriptions/{sub_id}/test", headers=auth_b).status_code == 404
    assert client.delete(f"/v1/webhooks/subscriptions/{sub_id}", headers=auth_b).status_code == 404

    # Tenant A can send a signed test event (mocked HTTP transport, zero live calls)
    captured: list[httpx.Request] = []

    def _mock_receiver(req: httpx.Request) -> httpx.Response:
        captured.append(req)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(webhooks, "_test_transport", httpx.MockTransport(_mock_receiver))
    test_resp = client.post(f"/v1/webhooks/subscriptions/{sub_id}/test", headers=auth_a)
    assert test_resp.status_code == 200, test_resp.text
    dlv = test_resp.json()
    assert dlv["status"] == "delivered"
    assert dlv["status_code"] == 200
    assert "supersecret" not in json.dumps(dlv)
    assert len(captured) == 1

    # Verify inbound signature via both local verifier and POST /v1/integrations/webhooks/verify
    req = captured[0]
    sig_hdr = req.headers[ac.SIGNATURE_HEADER]
    raw_body = req.content.decode("utf-8")
    ts = ac.verify_webhook_signature(secret_a, sig_hdr, raw_body)
    assert isinstance(ts, int)

    verify_ok = client.post(
        "/v1/integrations/webhooks/verify",
        json={"signature": sig_hdr, "body": raw_body},
        headers=auth_a,
    )
    assert verify_ok.status_code == 200, verify_ok.text
    assert verify_ok.json()["valid"] is True
    assert secret_a not in verify_ok.text

    # Tenant B's secret rejects Tenant A's signature with 401
    verify_wrong_tenant = client.post(
        "/v1/integrations/webhooks/verify",
        json={"signature": sig_hdr, "body": raw_body},
        headers=auth_b,
    )
    assert verify_wrong_tenant.status_code == 401

    # Tampered body -> 401
    verify_tampered = client.post(
        "/v1/integrations/webhooks/verify",
        json={"signature": sig_hdr, "body": raw_body + " "},
        headers=auth_a,
    )
    assert verify_tampered.status_code == 401

    # Expired replay -> 401
    old_sig = webhooks.sign(secret_a, int(time.time()) - 900, raw_body.encode("utf-8"))
    verify_expired = client.post(
        "/v1/integrations/webhooks/verify",
        json={"signature": old_sig, "body": raw_body, "tolerance_s": 300},
        headers=auth_a,
    )
    assert verify_expired.status_code == 401

    # Tenant A lists deliveries and deletes subscription
    deliveries = client.get(f"/v1/webhooks/subscriptions/{sub_id}/deliveries", headers=auth_a)
    assert deliveries.status_code == 200
    assert len(deliveries.json()) == 1

    deleted = client.delete(f"/v1/webhooks/subscriptions/{sub_id}", headers=auth_a)
    assert deleted.status_code == 200
    assert deleted.json() == {"id": sub_id, "unsubscribed": True}
    assert client.get(f"/v1/webhooks/subscriptions/{sub_id}", headers=auth_a).status_code == 404


@pytest.mark.db
@pytest.mark.usefixtures("only_own_webhooks")
def test_real_job_fanout_to_n8n_make_zapier_and_status_filter(client, make_tenant, monkeypatch):
    _public_dns_stub(monkeypatch)
    monkeypatch.setattr("video_studio.worker.enqueue", lambda _job_id: None)
    _, auth = make_tenant(f"int-fanout-{uuid.uuid4().hex[:8]}")
    _, auth_other = make_tenant(f"int-other-{uuid.uuid4().hex[:8]}")

    secret = client.post("/v1/webhooks/secret", headers=auth).json()["secret"]

    # Subscribe all three connectors: n8n, Make, Zapier
    subs: dict[str, str] = {}
    for conn, url in (
        ("n8n", "https://n8n.example.com/webhook/video-studio"),
        ("make", "https://hook.us1.make.com/abc123def456"),
        ("zapier", "https://hooks.zapier.com/hooks/catch/999/xyz"),
    ):
        r = client.post(
            "/v1/webhooks/subscriptions",
            json={"connector": conn, "target_url": url, "events": ["job.succeeded"]},
            headers=auth,
        )
        assert r.status_code == 201, r.text
        subs[conn] = r.json()["id"]

    # Create two jobs (NO per-job webhook_url!): one succeeds, one stays queued
    j1 = client.post("/v1/jobs", json={"topic": "How coral reefs grow"}, headers=auth)
    assert j1.status_code == 202, j1.text
    job1_id = j1.json()["id"]

    j2 = client.post("/v1/jobs", json={"topic": "How lightning forms"}, headers=auth)
    assert j2.status_code == 202, j2.text

    # Mark job1 SUCCEEDED with finished_at >= subscription created_at
    with session_scope() as db:
        row = db.get(Job, uuid.UUID(job1_id))
        assert row is not None
        row.status = JobStatus.SUCCEEDED
        row.finished_at = utcnow()
        row.result = {"duration_ms": 22500}

    # Zapier performList polling fallback: GET /v1/jobs?status=succeeded&limit=10
    polled = client.get("/v1/jobs", params={"status": "succeeded", "limit": 10}, headers=auth)
    assert polled.status_code == 200, polled.text
    assert [j["id"] for j in polled.json()] == [job1_id]
    assert client.get("/v1/jobs", params={"status": "succeeded", "limit": 10}, headers=auth_other).json() == []

    # Deliver due webhooks (including REST Hook fan-out) with mocked HTTP transport
    received: list[tuple[str, dict, dict]] = []

    def _receiver(req: httpx.Request) -> httpx.Response:
        received.append((req.headers.get("host", ""), dict(req.headers), json.loads(req.content.decode("utf-8"))))
        return httpx.Response(200, json={"received": True})

    monkeypatch.setattr(webhooks, "_test_transport", httpx.MockTransport(_receiver))
    count = webhooks.deliver_due(get_settings())
    assert count == 3
    assert len(received) == 3

    hosts = {host for host, _, _ in received}
    assert hosts == {"n8n.example.com", "hook.us1.make.com", "hooks.zapier.com"}
    for _host, hdrs, body in received:
        assert hdrs["x-vs-event"] == "job.succeeded"
        assert body["event"] == "job.succeeded"
        assert body["job"]["id"] == job1_id
        assert body["job"]["duration_ms"] == 22500
        ac.verify_webhook_signature(secret, hdrs["x-vs-signature"], json.dumps(body, separators=(",", ":")))

    # Idempotency: a second sweep must NOT double-deliver the same finished job
    assert webhooks.deliver_due(get_settings()) == 0
    assert len(received) == 3

    # Each subscription recorded 1 delivered record
    for sub_id in subs.values():
        dlvs = client.get(f"/v1/webhooks/subscriptions/{sub_id}/deliveries", headers=auth).json()
        assert len(dlvs) == 1
        assert dlvs[0]["status"] == "delivered"
        assert dlvs[0]["status_code"] == 200


@pytest.mark.db
def test_graphql_webhook_subscription_parity_and_isolation(client, make_tenant, monkeypatch):
    _public_dns_stub(monkeypatch)
    _, auth_a = make_tenant(f"int-gql-a-{uuid.uuid4().hex[:8]}")
    _, auth_b = make_tenant(f"int-gql-b-{uuid.uuid4().hex[:8]}")
    assert client.post("/v1/webhooks/secret", headers=auth_a).status_code == 201

    create_q = """
    mutation CreateSub($connector: String!, $url: String!, $events: [String!]) {
      createWebhookSubscription(connector: $connector, targetUrl: $url, events: $events) {
        id
        connector
        targetUrl
        events
        active
      }
    }
    """
    r = client.post(
        "/v1/graphql",
        json={
            "query": create_q,
            "variables": {
                "connector": "make",
                "url": "https://hook.us1.make.com/gqltest",
                "events": ["job.succeeded"],
            },
        },
        headers=auth_a,
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert "errors" not in data, data
    sub_id = data["data"]["createWebhookSubscription"]["id"]

    # Query as Tenant A
    list_q = """
    query ListSubs($id: String!) {
      webhookSubscriptions(connector: "make") { id connector targetUrl }
      webhookSubscription(id: $id) { id connector active }
      webhookSubscriptionDeliveries(subscriptionId: $id) { id status }
    }
    """
    r2 = client.post("/v1/graphql", json={"query": list_q, "variables": {"id": sub_id}}, headers=auth_a)
    assert r2.status_code == 200
    d2 = r2.json()
    assert "errors" not in d2, d2
    assert len(d2["data"]["webhookSubscriptions"]) == 1
    assert d2["data"]["webhookSubscription"]["id"] == sub_id

    # Cross-tenant query as Tenant B -> NOT_FOUND (404)
    iso_q = """
    query OtherSub($id: String!) {
      webhookSubscription(id: $id) { id }
    }
    """
    r3 = client.post("/v1/graphql", json={"query": iso_q, "variables": {"id": sub_id}}, headers=auth_b)
    assert r3.status_code == 200
    errs = r3.json().get("errors") or []
    assert errs and errs[0]["extensions"]["status"] == 404

    # Delete as Tenant A
    del_q = """
    mutation DelSub($id: String!) {
      deleteWebhookSubscription(id: $id)
    }
    """
    r4 = client.post("/v1/graphql", json={"query": del_q, "variables": {"id": sub_id}}, headers=auth_a)
    assert r4.status_code == 200
    assert r4.json()["data"]["deleteWebhookSubscription"] is True
