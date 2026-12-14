"""Job webhooks (VS-07-009): signing, retries, SSRF refusal, tenant isolation."""

import hashlib
import hmac
import json
import socket
import threading
import uuid
from datetime import timedelta
from unittest import mock

import httpx
import pytest
from sqlalchemy import select, update

from video_studio import webhooks
from video_studio.config import get_settings
from video_studio.db import Job, JobStatus, WebhookDelivery, WebhookSecret, session_scope, utcnow
from video_studio.providers import netguard
from video_studio.tenant_secrets import open_

URL = "https://hooks.example.com/video?token=abc"


@pytest.fixture
def no_queue(monkeypatch):
    monkeypatch.setattr("video_studio.worker.enqueue", mock.Mock())


@pytest.fixture
def receiver(monkeypatch):
    """Fake receiver: answers from `codes` in order (an exception is raised) and records each request."""
    calls: list[httpx.Request] = []
    codes: list = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        code = codes.pop(0) if codes else 200
        if isinstance(code, Exception):
            raise code
        return httpx.Response(code, headers={"Location": "https://169.254.169.254/"} if code == 302 else {})

    monkeypatch.setattr(webhooks, "_test_transport", httpx.MockTransport(handle))
    return mock.Mock(calls=calls, codes=codes)


@pytest.fixture
def tenant(client, make_tenant, no_queue):
    tenant_id, headers = make_tenant("hooks")
    r = client.post("/v1/webhooks/secret", headers=headers)
    assert r.status_code == 201
    return mock.Mock(id=tenant_id, headers=headers, secret=r.json()["secret"])


def _job(client, headers, **body) -> dict:
    r = client.post("/v1/jobs", json={"topic": "How tides work", "webhook_url": URL, **body}, headers=headers)
    assert r.status_code == 202, r.text
    return r.json()


def _finish(job_id: str, status=JobStatus.SUCCEEDED, **values) -> None:
    with session_scope() as db:
        db.execute(update(Job).where(Job.id == uuid.UUID(job_id)).values(status=status, finished_at=utcnow(), **values))


def _delivery(job_id: str) -> WebhookDelivery:
    with session_scope() as db:
        row = db.scalar(select(WebhookDelivery).where(WebhookDelivery.job_id == uuid.UUID(job_id)))
        db.expunge(row)
        return row


def _make_due(job_id: str) -> None:
    with session_scope() as db:
        db.execute(
            update(WebhookDelivery)
            .where(WebhookDelivery.job_id == uuid.UUID(job_id))
            .values(next_attempt_at=utcnow() - timedelta(seconds=1))
        )


@pytest.fixture(autouse=True)
def _only_this_tests_rows(only_own_webhooks):
    """deliver_due sweeps the whole table; other tests' rows must not be sent to this test's receiver."""


def test_finished_job_gets_one_signed_post(client, tenant, receiver):
    job = _job(client, tenant.headers)
    assert webhooks.deliver_due(get_settings()) == 0, "a queued job's webhook must wait"
    _finish(job["id"], result={"duration_ms": 12000})

    assert webhooks.deliver_due(get_settings()) == 1
    assert webhooks.deliver_due(get_settings()) == 0, "a delivered webhook is not sent twice"

    request = receiver.calls[0]
    fields = dict(p.split("=", 1) for p in request.headers["x-vs-signature"].split(","))
    want = hmac.new(tenant.secret.encode(), f"{fields['t']}.".encode() + request.content, hashlib.sha256).hexdigest()
    assert fields["v1"] == want
    body = json.loads(request.content)
    assert body["event"] == request.headers["x-vs-event"] == "job.succeeded"
    assert body["job"]["id"] == job["id"] and body["job"]["duration_ms"] == 12000
    assert body["id"] == request.headers["x-vs-delivery"]
    assert body["job"]["files_url"].endswith(f"/v1/jobs/{job['id']}/files")
    # The connection goes to the checked address; the name is kept for TLS and the Host header.
    assert request.url.host == "93.184.215.14" and request.url.query == b"token=abc"
    assert request.headers["host"] == "hooks.example.com"
    assert request.extensions["sni_hostname"] == "hooks.example.com"

    state = client.get(f"/v1/jobs/{job['id']}/webhook", headers=tenant.headers).json()
    assert state["status"] == "delivered" and state["attempts"] == 1 and state["last_status_code"] == 200
    assert state["delivered_at"] and state["next_attempt_at"] is None


def test_cancelled_job_is_reported(client, tenant, receiver):
    job = _job(client, tenant.headers)
    assert client.post(f"/v1/jobs/{job['id']}/cancel", headers=tenant.headers).status_code == 200
    webhooks.deliver_due(get_settings())
    assert json.loads(receiver.calls[0].content)["event"] == "job.cancelled"


def test_failures_back_off_then_stop(client, tenant, receiver):
    job = _job(client, tenant.headers)
    _finish(job["id"], status=JobStatus.FAILED, error="boom")
    receiver.codes.extend([500, httpx.ConnectTimeout("slow"), httpx.ConnectError("down"), 404, 302, 503])

    for attempt, wait in enumerate(webhooks.BACKOFF_S, start=1):
        before = utcnow()
        assert webhooks.deliver_due(get_settings()) == 1
        row = _delivery(job["id"])
        assert row.status == "pending" and row.attempts == attempt
        assert timedelta(seconds=wait - 5) < row.next_attempt_at - before < timedelta(seconds=wait + 5)
        assert webhooks.deliver_due(get_settings()) == 0, "not due until the backoff passes"
        _make_due(job["id"])

    assert webhooks.deliver_due(get_settings()) == 1
    row = _delivery(job["id"])
    assert row.status == "failed" and row.attempts == webhooks.MAX_ATTEMPTS and row.last_status_code == 503
    _make_due(job["id"])
    assert webhooks.deliver_due(get_settings()) == 0
    assert len(receiver.calls) == webhooks.MAX_ATTEMPTS


def test_receiver_that_never_finishes_is_cut_off_at_the_deadline(client, tenant, monkeypatch):
    """httpx's timeout is per read, so a dripping receiver has to be stopped from outside the request."""
    release = threading.Event()

    def stall(_request):
        release.wait(30)
        return httpx.Response(200)

    monkeypatch.setattr(webhooks, "_test_transport", httpx.MockTransport(stall))
    monkeypatch.setattr(webhooks, "DEADLINE_S", 0.2)
    job = _job(client, tenant.headers)
    _finish(job["id"])
    try:
        assert webhooks.deliver_due(get_settings()) == 1
        row = _delivery(job["id"])
        assert row.status == "pending" and row.last_error == "timed out"
    finally:
        release.set()


def test_redirect_is_not_followed(client, tenant, receiver):
    job = _job(client, tenant.headers)
    _finish(job["id"])
    receiver.codes.append(302)
    webhooks.deliver_due(get_settings())
    assert len(receiver.calls) == 1
    row = _delivery(job["id"])
    assert row.status == "pending" and row.last_error == "redirect not followed"


def test_worker_that_died_on_the_last_attempt_ends_the_delivery(client, tenant, receiver):
    job = _job(client, tenant.headers)
    _finish(job["id"])
    with session_scope() as db:
        db.execute(update(WebhookDelivery).where(WebhookDelivery.job_id == uuid.UUID(job["id"])).values(attempts=6))
    assert webhooks.deliver_due(get_settings()) == 0
    assert _delivery(job["id"]).status == "failed" and receiver.calls == []


def test_host_that_turned_internal_is_refused_at_send_time_without_retry(client, tenant, receiver, monkeypatch):
    """DNS rebinding: the host was public when the job was created and points inside when the job finishes."""
    job = _job(client, tenant.headers)
    _finish(job["id"])
    monkeypatch.setattr(
        netguard, "_resolve", lambda h, p, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", p))]
    )
    webhooks.deliver_due(get_settings())
    assert receiver.calls == []
    row = _delivery(job["id"])
    assert row.status == "failed" and row.last_error == "host is not public"
    assert "10.0.0.5" not in client.get(f"/v1/jobs/{job['id']}/webhook", headers=tenant.headers).text


def test_unreadable_secret_never_sends_unsigned(client, tenant, receiver):
    job = _job(client, tenant.headers)
    _finish(job["id"])
    with session_scope() as db:
        db.execute(
            update(WebhookSecret)
            .where(WebhookSecret.tenant_id == uuid.UUID(tenant.id))
            .values(sealed="v1:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")
        )
    webhooks.deliver_due(get_settings())
    assert receiver.calls == []
    row = _delivery(job["id"])
    assert row.status == "pending" and row.last_error == "signing secret unavailable"


def test_secret_rotation_signs_with_the_new_secret_and_is_stored_sealed(client, tenant, receiver):
    job = _job(client, tenant.headers)
    _finish(job["id"])
    new = client.post("/v1/webhooks/secret", headers=tenant.headers).json()["secret"]
    assert new != tenant.secret and new.startswith("whsec_")
    with session_scope() as db:
        sealed = db.get(WebhookSecret, uuid.UUID(tenant.id)).sealed
    assert new not in sealed
    assert open_(get_settings().signing_secret, uuid.UUID(tenant.id), sealed) == new
    webhooks.deliver_due(get_settings())
    request = receiver.calls[0]
    t = request.headers["x-vs-signature"].split(",")[0][2:]
    assert request.headers["x-vs-signature"] == webhooks.sign(new, int(t), request.content)


def test_secret_state_never_returns_the_secret(client, tenant, make_tenant):
    r = client.get("/v1/webhooks/secret", headers=tenant.headers)
    assert r.json()["configured"] is True and "secret" not in r.json() and tenant.secret not in r.text
    _, other = make_tenant("no-secret")
    assert client.get("/v1/webhooks/secret", headers=other).json() == {"configured": False, "created_at": None}


@pytest.mark.parametrize(
    "url",
    [
        "http://hooks.example.com/x",
        "ftp://hooks.example.com/x",
        "https://",
        "https://user:pass@hooks.example.com/x",
        "https://hooks.example.com:notaport/x",
        "not a url",
        "https://hooks.example.com/" + "x" * 2100,
    ],
)
def test_bad_urls_are_422(client, tenant, url):
    r = client.post("/v1/jobs", json={"topic": "How tides work", "webhook_url": url}, headers=tenant.headers)
    assert r.status_code == 422


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.5", "169.254.169.254", "192.168.1.1", "::1"])
def test_internal_host_is_422_and_makes_no_job(client, tenant, monkeypatch, address):
    monkeypatch.setattr(
        netguard, "_resolve", lambda h, p, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, p))]
    )
    r = client.post("/v1/jobs", json={"topic": "An internal target", "webhook_url": URL}, headers=tenant.headers)
    assert r.status_code == 422 and "public" in r.text and address not in r.text
    with session_scope() as db:
        assert (
            db.scalar(select(Job).where(Job.tenant_id == uuid.UUID(tenant.id), Job.topic == "An internal target"))
            is None
        )


def test_unresolvable_host_is_422(client, tenant, monkeypatch):
    def fail(*_a, **_k):
        raise socket.gaierror("nope")

    monkeypatch.setattr(netguard, "_resolve", fail)
    r = client.post("/v1/jobs", json={"topic": "How tides work", "webhook_url": URL}, headers=tenant.headers)
    assert r.status_code == 422 and "resolved" in r.text


def test_webhook_needs_a_secret_first(client, make_tenant, no_queue):
    _, headers = make_tenant("no-secret-yet")
    r = client.post("/v1/jobs", json={"topic": "How tides work", "webhook_url": URL}, headers=headers)
    assert r.status_code == 422 and "/v1/webhooks/secret" in r.text


def test_job_without_a_webhook_has_no_delivery(client, tenant):
    r = client.post("/v1/jobs", json={"topic": "How tides work"}, headers=tenant.headers)
    assert client.get(f"/v1/jobs/{r.json()['id']}/webhook", headers=tenant.headers).status_code == 404


def test_other_tenant_gets_404(client, tenant, make_tenant):
    job = _job(client, tenant.headers)
    _, other = make_tenant("other")
    r = client.get(f"/v1/jobs/{job['id']}/webhook", headers=other)
    assert r.status_code == 404 and URL not in r.text


def test_secret_routes_need_a_key(client):
    assert client.post("/v1/webhooks/secret").status_code == 401
    assert client.get("/v1/webhooks/secret").status_code == 401
    assert client.get(f"/v1/jobs/{uuid.uuid4()}/webhook").status_code == 401


def test_idempotent_replay_makes_no_second_delivery_and_conflicts_on_a_new_url(client, tenant):
    headers = {**tenant.headers, "Idempotency-Key": "hook-1"}
    first = _job(client, headers)
    assert _job(client, headers)["id"] == first["id"]
    with session_scope() as db:
        rows = db.scalars(select(WebhookDelivery).where(WebhookDelivery.job_id == uuid.UUID(first["id"]))).all()
    assert len(rows) == 1
    other = {"topic": "How tides work", "webhook_url": "https://hooks.example.com/other"}
    assert client.post("/v1/jobs", json=other, headers=headers).status_code == 409
    assert client.post("/v1/jobs", json={"topic": "How tides work"}, headers=headers).status_code == 409


def test_two_sweeps_at_once_send_once(client, tenant, receiver):
    from concurrent.futures import ThreadPoolExecutor

    job = _job(client, tenant.headers)
    _finish(job["id"])
    with ThreadPoolExecutor(4) as pool:
        counts = list(pool.map(lambda _: webhooks.deliver_due(get_settings()), range(4)))
    assert sum(counts) == 1 and len(receiver.calls) == 1


def test_llms_txt_is_public_and_names_every_tool_and_route(client):
    from video_studio.api import app

    r = client.get("/llms.txt")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    assert r.text.startswith("# Video Studio\n\n> ")
    assert "http://testserver" in r.text and "{" not in r.text.replace('{"topic": "How tides work"}', "").replace(
        "{id}", ""
    )
    live = set(app.openapi()["paths"])
    for path in ("/v1/jobs", "/v1/jobs/{job_id}", "/v1/jobs/{job_id}/files", "/v1/jobs/{job_id}/webhook"):
        assert path in live
    for name in ("create_job", "job_status", "job_files", "list_templates", "list_voices", "webhook_url"):
        assert name in r.text


def test_a_job_that_keeps_killing_its_worker_sends_job_failed(client, tenant, receiver):
    """A crash-looping job (F1) ends FAILED like any other failure, so its webhook fires once with job.failed."""
    from video_studio.jobs import WORKER_LOST_ERROR, claim, reap_stale

    job = _job(client, tenant.headers)
    job_id = uuid.UUID(job["id"])
    for _ in range(get_settings().max_retries + 2):
        if claim(job_id) is None:
            break
        with session_scope() as db:
            db.execute(update(Job).where(Job.id == job_id).values(heartbeat_at=utcnow() - timedelta(minutes=10)))
        reap_stale()

    assert webhooks.deliver_due(get_settings()) == 1
    body = json.loads(receiver.calls[0].content)
    assert body["event"] == "job.failed"
    assert body["job"]["error"] == WORKER_LOST_ERROR
    assert body["job"]["finished_at"] is not None


def test_old_delivery_attempt_cannot_overwrite_the_retry(client, tenant):
    job = _job(client, tenant.headers)
    _finish(job["id"])
    started = utcnow()
    (first,) = webhooks._claim(started)
    (retry,) = webhooks._claim(started + timedelta(seconds=webhooks.LEASE_S + 1))
    assert first["id"] == retry["id"]
    assert webhooks._record(retry["id"], retry["attempts"], 200, None, False) == "delivered"
    assert webhooks._record(first["id"], first["attempts"], 503, "receiver unavailable", True) == "delivered"
    receipt = _delivery(job["id"])
    assert (receipt.status, receipt.attempts, receipt.last_status_code) == ("delivered", 2, 200)
