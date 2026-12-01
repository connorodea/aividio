# ruff: noqa: F811
"""Compatible POST bodies, request replay, encrypted targets and native webhook signatures."""

import hashlib
import hmac
import json
from uuid import UUID

import pytest
from sqlalchemy import select, update

from tests.test_agent import agent_on, model, text  # noqa: F401
from tests.test_descript_agent_jobs import project
from tests.test_descript_import import _data, _wav
from tests.test_webhooks import _make_due, receiver  # noqa: F401
from video_studio import webhooks, worker
from video_studio.config import get_settings
from video_studio.db import Job, JobStatus, StudioProject, WebhookDelivery, session_scope, utcnow
from video_studio.jobs import execute

URL = "https://hooks.example.org/customer/fixture-path?receipt=fixture-query"
JOBS = "/v1/descript/jobs"


@pytest.fixture(autouse=True)
def isolate_sweep(database, monkeypatch):
    with session_scope() as db:
        db.execute(update(WebhookDelivery).values(status="failed"))
    monkeypatch.setattr(worker, "enqueue", lambda _: None)
    monkeypatch.setenv("VS_PUBLIC_BASE_URL", "https://testserver")
    monkeypatch.setattr(get_settings(), "public_base_url", "https://testserver")


@pytest.mark.parametrize("kind", ["agent", "publish", "url", "direct"])
def test_callback_replay_cancellation_and_encrypted_delivery(client, make_tenant, kind, model, receiver):
    tenant, auth = make_tenant()
    route = JOBS + "/import/project_media"
    if kind == "agent":
        model(text("unused"))
        route, body = JOBS + "/agent", {"project_id": project(tenant), "prompt": "Read this cut."}
    elif kind == "publish":
        created = client.post("/v1/studio/media", headers=auth, files={"file": ("source.wav", _wav(), "audio/wav")})
        assert created.status_code == 201, created.text
        pid = created.json()["id"]
        route, body = JOBS + "/publish", {"project_id": pid}
    elif kind == "url":
        body = _data()
    else:
        body = {"add_media": {"source.wav": {"content_type": "audio/wav", "file_size": 5000}}}

    key = {**auth, "Idempotency-Key": "one-request"}
    result = client.post(route, headers=key, json={**body, "callback_url": URL})
    assert result.status_code == 201, result.text
    jid = result.json()["job_id"]
    assert client.post(route, headers=key, json={**body, "callback_url": URL}).json() == result.json()
    for other in (body, {**body, "callback_url": URL + "2"}):
        assert client.post(route, headers=key, json=other).status_code == 409
    with session_scope() as db:
        delivery = db.scalars(select(WebhookDelivery).where(WebhookDelivery.job_id == UUID(jid))).one()
        stored = str((delivery.url, delivery.descript_target, db.get_one(Job, UUID(jid)).options))
        assert delivery.descript_target and "fixture-path" not in stored and "fixture-query" not in stored

    assert webhooks.deliver_due(get_settings()) == 0
    assert client.delete(f"{JOBS}/{jid}", headers=auth).status_code == 204
    expected = client.get(f"{JOBS}/{jid}", headers=auth).json()
    assert expected["job_state"] == "cancelled"
    receiver.codes.extend([503, 204])
    assert webhooks.deliver_due(get_settings()) == 1
    _make_due(jid)
    assert webhooks.deliver_due(get_settings()) == 1
    assert webhooks.deliver_due(get_settings()) == 0
    first, second = receiver.calls
    assert json.loads(first.content) == json.loads(second.content) == expected
    assert first.headers["x-vs-delivery"] == second.headers["x-vs-delivery"]
    assert first.url.path == "/customer/fixture-path" and first.url.query == b"receipt=fixture-query"
    assert first.headers["host"] == "hooks.example.org"


def test_callback_success_uses_polled_status_and_existing_signing_key(client, make_tenant, model, receiver):
    tenant, auth = make_tenant()
    secret = client.post("/v1/webhooks/secret", headers=auth).json()["secret"]
    pid = project(tenant)
    model(text("The cut has three words."))
    reply = client.post(JOBS + "/agent", headers=auth, json={"prompt": "Read.", "project_id": pid, "callback_url": URL})
    jid = UUID(reply.json()["job_id"])
    assert execute(jid, get_settings(), None, True) == JobStatus.SUCCEEDED
    assert webhooks.deliver_due(get_settings()) == 1
    req = receiver.calls[0]
    assert json.loads(req.content) == client.get(f"{JOBS}/{jid}", headers=auth).json()
    assert json.loads(req.content)["result"]["status"] == "success"
    sig = dict(part.split("=", 1) for part in req.headers["x-vs-signature"].split(","))
    assert sig["v1"] == hmac.new(secret.encode(), sig["t"].encode() + b"." + req.content, hashlib.sha256).hexdigest()

    # Withdrawal before a retry prevents the callback from exposing the deleted project's transcript or response.
    with session_scope() as db:
        row = db.scalar(select(WebhookDelivery).where(WebhookDelivery.job_id == jid))
        row.status, row.next_attempt_at = "pending", utcnow()
        db.get_one(StudioProject, UUID(pid)).deleted_at = utcnow()
    assert webhooks.deliver_due(get_settings()) == 1
    assert len(receiver.calls) == 1
    with session_scope() as db:
        assert db.scalar(select(WebhookDelivery.status).where(WebhookDelivery.job_id == jid)) == "failed"
