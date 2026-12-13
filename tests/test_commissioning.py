"""Commissioning (UPS-691 slice 1): synthetic evidence -> five revisable concepts -> approval -> dry-run handoff.

Ported from Spectanda VCA-WP001. Every evidence item here is SYNTHETIC fixture data, never channel analytics.
Real routes under /v1/commissioning, tenant auth from the API key, PostgreSQL via the shared test database.
"""

import json

from fastapi.testclient import TestClient

from tests.test_cli_more import _out, console, use_client  # noqa: F401  (pytest fixtures)
from video_studio import cli
from video_studio.api import app
from video_studio.client import Client, ClientConfig

RUNS = "/v1/commissioning/runs"
COMMISSIONS = "/v1/commissioning/commissions"


def _channel(client, headers, slug="wood-daily"):
    r = client.post("/v1/channels", headers=headers, json={"slug": slug, "name": "Wood Daily"})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _run(client, headers, pid, fixture="synthetic-sufficient", count=5):
    return client.post(
        RUNS, headers=headers, json={"channel_profile_id": pid, "fixture_id": fixture, "requested_count": count}
    )


def _start(client, headers, pid, **kwargs):
    r = _run(client, headers, pid, **kwargs)
    assert r.status_code == 201, r.text
    return r.json()


def _decide(client, headers, cid, body):
    return client.post(f"/v1/commissioning/commissions/{cid}/decisions", headers=headers, json=body)


def _view(client, headers, cid):
    r = client.get(f"{COMMISSIONS}/{cid}", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def test_sufficient_fixture_yields_five_distinct_sourced_concepts(client, make_tenant):
    from video_studio.commissioning import fixtures
    from video_studio.commissioning.hashing import content_hash

    tid, headers = make_tenant("comm-sufficient")
    pid = _channel(client, headers)
    r = _run(client, headers, pid)
    assert r.status_code == 201, r.text
    run = r.json()
    assert run["produced_count"] == 5 and run["shortfall"] is None

    listed = client.get(COMMISSIONS, headers=headers, params={"run_id": run["run_id"]})
    assert listed.status_code == 200, listed.text
    commissions = listed.json()
    assert len(commissions) == 5
    assert len({c["topic_key"] for c in commissions}) == 5

    fixture_hash = {
        item["evidence_id"]: content_hash(fixtures.canonical_item(item)) for item in fixtures.SUFFICIENT_EVIDENCE
    }
    for c in commissions:
        assert c["current_revision"] == 1
        assert c["status"] == "ready_for_review"
        assert c["channel_profile_id"] == pid and c["profile_version"] == 1
        payload = c["revision"]["payload"]
        citations = payload["evidence_citations"]
        assert len(citations) >= 2
        for cite in citations:
            assert cite["content_hash"] == fixture_hash[cite["evidence_id"]]
            assert cite["classification"] == "synthetic"
            assert cite["source"].startswith(fixtures.SYNTHETIC_SOURCE)


def test_insufficient_fixture_reports_shortfall_without_fabrication(client, make_tenant):
    tid, headers = make_tenant("comm-shortfall")
    pid = _channel(client, headers)
    r = _run(client, headers, pid, fixture="synthetic-insufficient", count=5)
    assert r.status_code == 201, r.text
    run = r.json()
    assert run["produced_count"] == 2
    assert run["shortfall"]["shortfall_count"] == 3
    unsupported = {u["topic_key"] for u in run["shortfall"]["unsupported_candidates"]}
    assert unsupported == {"small_shop", "first_project", "tool_mistakes"}

    listed = client.get(COMMISSIONS, headers=headers, params={"run_id": run["run_id"]}).json()
    assert len(listed) == 2
    assert {c["topic_key"] for c in listed}.isdisjoint(unsupported)


def test_revision_and_approval_hash_binding(client, make_tenant):
    tid, headers = make_tenant("comm-binding")
    pid = _channel(client, headers)
    commissions = _start(client, headers, pid)["commissions"]
    cid = commissions[0]["commission_id"]
    h1 = commissions[0]["revision"]["content_hash"]

    revised = _decide(
        client,
        headers,
        cid,
        {
            "decision": "revise",
            "revision": 1,
            "content_hash": h1,
            "notes": "tighter hook",
            "changes": {"hook": "A sharper hook for the sharpening video."},
        },
    )
    assert revised.status_code == 201, revised.text
    view = _view(client, headers, cid)
    assert view["current_revision"] == 2
    assert view["revision"]["status"] == "draft"
    assert {r["revision"]: r["status"] for r in view["revisions"]} == {1: "superseded", 2: "draft"}
    h2 = view["revision"]["content_hash"]
    assert h2 != h1

    stale = _decide(client, headers, cid, {"decision": "approve", "revision": 1, "content_hash": h1, "notes": "ok"})
    assert stale.status_code == 409
    # A draft cannot be approved, whatever hash is sent.
    before_submit = _decide(client, headers, cid, {"decision": "approve", "revision": 2, "content_hash": h2})
    assert before_submit.status_code == 409

    submitted = client.post(f"/v1/commissioning/commissions/{cid}/revisions/2/submit", headers=headers)
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["status"] == "ready_for_review"

    # Now revision 2 is ready_for_review, so a wrong hash reaches the hash check and is refused by it.
    mutated = "0" * 64 if h2 != "0" * 64 else "1" * 64
    wrong_hash = _decide(client, headers, cid, {"decision": "approve", "revision": 2, "content_hash": mutated})
    assert wrong_hash.status_code == 409
    assert "content_hash" in wrong_hash.json()["detail"]
    assert _view(client, headers, cid)["status"] == "ready_for_review"

    approved = _decide(client, headers, cid, {"decision": "approve", "revision": 2, "content_hash": h2, "notes": "go"})
    assert approved.status_code == 201, approved.text
    assert approved.json()["actor"] == "you"  # plain label for the user, never an internal key id
    assert _view(client, headers, cid)["status"] == "approved"

    brief = client.get(f"{COMMISSIONS}/{cid}/brief", headers=headers)
    assert brief.status_code == 200, brief.text
    body = brief.json()
    assert body["payload"]["publication_authorized"] is False
    assert body["payload"]["approved_revision"] == 2
    assert body["payload"]["approved_revision_hash"] == h2
    assert body["payload"]["hook"] == "A sharper hook for the sharpening video."


def test_decision_and_dispatch_idempotency(client, make_tenant):
    tid, headers = make_tenant("comm-idem")
    pid = _channel(client, headers)
    commissions = _start(client, headers, pid)["commissions"]
    cid, other = commissions[0]["commission_id"], commissions[1]["commission_id"]
    h1 = commissions[0]["revision"]["content_hash"]

    approve = {"decision": "approve", "revision": 1, "content_hash": h1, "notes": "ok"}
    first = _decide(client, headers, cid, approve)
    assert first.status_code == 201, first.text
    replay = _decide(client, headers, cid, approve)
    assert replay.status_code == 200, replay.text
    assert replay.json()["idempotent"] is True
    assert replay.json()["decision_id"] == first.json()["decision_id"]
    assert _decide(client, headers, cid, {**approve, "decision": "reject"}).status_code == 409

    bh = client.get(f"{COMMISSIONS}/{cid}/brief", headers=headers).json()["brief_hash"]
    key = {"Idempotency-Key": "idem-key-1"}
    dispatch_url = f"/v1/commissioning/commissions/{cid}/dispatch"
    body = {"producer": "dry_run", "brief_hash": bh}
    receipt = client.post(dispatch_url, headers={**headers, **key}, json=body)
    assert receipt.status_code == 201, receipt.text
    assert receipt.json()["dry_run"] is True
    assert "downstream_job_id" not in receipt.json()  # no job exists in a dry run, so none is shown
    again = client.post(dispatch_url, headers={**headers, **key}, json=body)
    assert again.status_code == 200, again.text
    assert again.json()["replayed"] is True
    assert again.json()["receipt_id"] == receipt.json()["receipt_id"]

    # Reusing the key for a different dispatch (another brief) is a conflict.
    reused_key = client.post(
        dispatch_url, headers={**headers, **key}, json={"producer": "dry_run", "brief_hash": "0" * 64}
    )
    assert reused_key.status_code == 409
    other_commission = client.post(
        f"/v1/commissioning/commissions/{other}/dispatch", headers={**headers, **key}, json=body
    )
    assert other_commission.status_code == 409
    # A fresh key for a producer that is not in this release reaches the 422 path.
    unavailable = client.post(
        dispatch_url,
        headers={**headers, "Idempotency-Key": "idem-key-unavailable"},
        json={"producer": "filmfusion_job", "brief_hash": bh},
    )
    assert unavailable.status_code == 422, unavailable.text
    assert "not available in this release" in unavailable.json()["detail"]


def test_reject_and_defer_are_reviewable_not_dead_ends(client, make_tenant):
    tid, headers = make_tenant("comm-reject-defer")
    pid = _channel(client, headers)
    rejected, deferred, reworked = _start(client, headers, pid)["commissions"][:3]
    rej_id, def_id, rew_id = rejected["commission_id"], deferred["commission_id"], reworked["commission_id"]

    # ready_for_review -> rejected is final: no later approval, and no brief.
    h_rej = rejected["revision"]["content_hash"]
    rej = _decide(client, headers, rej_id, {"decision": "reject", "revision": 1, "content_hash": h_rej, "notes": "no"})
    assert rej.status_code == 201, rej.text
    assert _view(client, headers, rej_id)["status"] == "rejected"
    assert (
        _decide(client, headers, rej_id, {"decision": "approve", "revision": 1, "content_hash": h_rej}).status_code
        == 409
    )
    assert client.get(f"{COMMISSIONS}/{rej_id}/brief", headers=headers).status_code == 409

    # ready_for_review -> deferred is parked, not final: the same defer replays, and a later approval is accepted.
    h_def = deferred["revision"]["content_hash"]
    defer = {"decision": "defer", "revision": 1, "content_hash": h_def, "notes": "later"}
    first = _decide(client, headers, def_id, defer)
    assert first.status_code == 201, first.text
    assert _view(client, headers, def_id)["status"] == "deferred"
    replay = _decide(client, headers, def_id, defer)
    assert replay.status_code == 200 and replay.json()["idempotent"] is True
    later = _decide(client, headers, def_id, {"decision": "approve", "revision": 1, "content_hash": h_def})
    assert later.status_code == 201, later.text
    assert _view(client, headers, def_id)["status"] == "approved"
    assert client.get(f"{COMMISSIONS}/{def_id}/brief", headers=headers).status_code == 200

    # deferred -> revise: a deferred revision can be reworked into a new revision, then reviewed again.
    h_rew = reworked["revision"]["content_hash"]
    assert (
        _decide(client, headers, rew_id, {"decision": "defer", "revision": 1, "content_hash": h_rew}).status_code == 201
    )
    reworked_out = _decide(
        client,
        headers,
        rew_id,
        {"decision": "revise", "revision": 1, "content_hash": h_rew, "changes": {"hook": "Reworked hook."}},
    )
    assert reworked_out.status_code == 201, reworked_out.text
    view = _view(client, headers, rew_id)
    assert view["current_revision"] == 2 and view["revision"]["status"] == "draft"
    h_new = view["revision"]["content_hash"]
    assert client.post(f"{COMMISSIONS}/{rew_id}/revisions/2/submit", headers=headers).status_code == 200
    done = _decide(client, headers, rew_id, {"decision": "approve", "revision": 2, "content_hash": h_new})
    assert done.status_code == 201, done.text
    brief = client.get(f"{COMMISSIONS}/{rew_id}/brief", headers=headers).json()
    assert brief["payload"]["hook"] == "Reworked hook."


def test_tenant_isolation_and_cli_roundtrip(client, make_tenant, monkeypatch, console, use_client):  # noqa: F811
    tid_a, headers_a = make_tenant("comm-tenant-a")
    tid_b, headers_b = make_tenant("comm-tenant-b")
    pid_a = _channel(client, headers_a)
    commissions = _start(client, headers_a, pid_a)["commissions"]
    cid = commissions[0]["commission_id"]
    h1 = commissions[0]["revision"]["content_hash"]

    assert client.get(f"{COMMISSIONS}/{cid}", headers=headers_b).status_code == 404
    assert (
        _decide(client, headers_b, cid, {"decision": "approve", "revision": 1, "content_hash": h1}).status_code == 404
    )
    assert client.get(f"{COMMISSIONS}/{cid}/brief", headers=headers_b).status_code == 404
    dispatch = client.post(
        f"/v1/commissioning/commissions/{cid}/dispatch",
        headers={**headers_b, "Idempotency-Key": "cross-tenant"},
        json={"producer": "dry_run", "brief_hash": "0" * 64},
    )
    assert dispatch.status_code == 404
    assert client.get(COMMISSIONS, headers=headers_b).json() == []
    assert _run(client, headers_b, pid_a).status_code == 404

    # Submit and receipts are tenant-scoped too: tenant B gets 404 for tenant A's revision and receipt.
    submit_b = client.post(f"{COMMISSIONS}/{cid}/revisions/1/submit", headers=headers_b)
    assert submit_b.status_code == 404
    approved_a = _decide(client, headers_a, cid, {"decision": "approve", "revision": 1, "content_hash": h1})
    assert approved_a.status_code == 201, approved_a.text
    brief_hash_a = client.get(f"{COMMISSIONS}/{cid}/brief", headers=headers_a).json()["brief_hash"]
    receipt_a = client.post(
        f"/v1/commissioning/commissions/{cid}/dispatch",
        headers={**headers_a, "Idempotency-Key": "tenant-a-receipt"},
        json={"producer": "dry_run", "brief_hash": brief_hash_a},
    )
    assert receipt_a.status_code == 201, receipt_a.text
    receipt_id_a = receipt_a.json()["receipt_id"]
    assert client.get(f"/v1/commissioning/receipts/{receipt_id_a}", headers=headers_b).status_code == 404
    assert client.get(f"/v1/commissioning/receipts/{receipt_id_a}", headers=headers_a).status_code == 200

    # CLI roundtrip, end to end, against the same app through TestClient (tenant A's key).
    with TestClient(app, headers=headers_a) as tc:
        monkeypatch.setattr(cli, "_client", lambda: Client(ClientConfig("http://testserver", "unused"), http=tc))

        def run_cli(*args: str) -> tuple[int, str]:
            _out(console)  # drain anything an earlier command left in the recording console
            rc = cli.main(["commissioning", *args])
            return rc, _out(console)

        rc, out = run_cli("run", "--channel", pid_a, "--fixture", "synthetic-sufficient")
        assert rc == 0, out
        run = json.loads(out)
        assert len(run["commissions"]) == 5
        cid = run["commissions"][0]["commission_id"]
        h1 = run["commissions"][0]["revision"]["content_hash"]

        rc, out = run_cli("list", "--run", run["run_id"])
        assert rc == 0 and cid in out

        rc, out = run_cli("show", cid)
        assert rc == 0 and json.loads(out)["current_revision"] == 1

        rc, out = run_cli("revise", cid, "--revision", "1", "--hash", h1, "--hook", "CLI hook")
        assert rc == 0, out
        h2 = json.loads(out)["new_revision"]["content_hash"]

        rc, _ = run_cli("approve", cid, "--revision", "1", "--hash", h1)  # stale revision: refused
        assert rc == 5

        rc, out = run_cli("submit", cid, "--revision", "2")
        assert rc == 0, out
        rc, out = run_cli("approve", cid, "--revision", "2", "--hash", h2)
        assert rc == 0, out

        rc, out = run_cli("brief", cid)
        assert rc == 0, out
        brief = json.loads(out)
        assert brief["payload"]["hook"] == "CLI hook"
        assert brief["payload"]["publication_authorized"] is False

        dispatch = ["dispatch", cid, "--brief-hash", brief["brief_hash"], "--idempotency-key", "cli-key-1"]
        rc, out = run_cli(*dispatch)
        assert rc == 0, out
        receipt = json.loads(out)
        assert receipt["replayed"] is False and receipt["dry_run"] is True

        rc, out = run_cli(*dispatch)
        assert rc == 0, out
        assert json.loads(out)["receipt_id"] == receipt["receipt_id"]
        assert json.loads(out)["replayed"] is True

        rc, out = run_cli("receipt", receipt["receipt_id"])
        assert rc == 0 and json.loads(out)["receipt_id"] == receipt["receipt_id"]
