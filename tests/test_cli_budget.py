"""CLI and Client tests for `video-studio budget summary | list | show | reconcile`."""

from __future__ import annotations

import json

import httpx
import pytest

from tests.test_cli_more import FakeClient, _out, console, use_client  # noqa: F401
from video_studio import cli
from video_studio.client import Client, ClientConfig, ClientError

SUMMARY = {
    "month": "2026-12",
    "job_id": None,
    "tenant_cap_usd": 10.0,
    "settled_usd": 0.12,
    "reserved_usd": 0.05,
    "uncertain_usd": 0.03,
    "charged_usd": 0.2,
    "remaining_tenant_usd": 9.8,
    "reservations": 3,
    "settled_count": 1,
    "reserved_count": 1,
    "uncertain_count": 1,
    "released_count": 0,
    "unresolved_count": 1,
    "to_reconcile": [],
}

RESERVATION = {
    "id": "11111111-1111-4111-8111-111111111111",
    "tenant_id": "22222222-2222-4222-8222-222222222222",
    "job_id": "33333333-3333-4333-8333-333333333333",
    "entry_kind": "provider",
    "state": "uncertain",
    "provider": "replicate",
    "model": "black-forest-labs/flux-schnell",
    "operation": "replicate image 'ocean'",
    "idempotency_key": "job:3333:replicate:image:0",
    "provider_request_id": "pred_abc",
    "reserved_usd": 0.003,
    "actual_usd": None,
    "charged_usd": 0.003,
    "estimated": True,
    "attempts": 2,
    "note": "network drop",
    "created_at": "2026-12-12T10:00:00+00:00",
    "updated_at": "2026-12-12T10:01:00+00:00",
    "settled_at": None,
}

RECONCILED = {
    **RESERVATION,
    "state": "settled",
    "actual_usd": 0.003,
    "charged_usd": 0.003,
    "estimated": False,
    "note": "reconciled: console verified",
    "settled_at": "2026-12-12T10:05:00+00:00",
}


def test_budget_summary_human_and_json(console, capsys, use_client):  # noqa: F811
    fake = use_client(FakeClient(budget_summary=SUMMARY))
    assert cli.main(["budget", "summary", "--month", "2026-12"]) == 0
    assert fake.calls == [("budget_summary", (), {"month": "2026-12", "job_id": None})]
    out = _out(console)
    assert "2026-12" in out and "0.200000" in out and "$10.0000" in out

    capsys.readouterr()
    assert cli.main(["budget", "summary", "--job-id", "j1", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == SUMMARY


def test_budget_summary_error_exits_1(capsys, use_client):  # noqa: F811
    use_client(FakeClient(budget_summary=ClientError("month must look like 2026-10")))
    assert cli.main(["budget", "summary", "--month", "bad"]) == 1
    assert "2026-10" in capsys.readouterr().err


def test_budget_list_human_and_json(console, capsys, use_client):  # noqa: F811
    fake = use_client(FakeClient(budget_reservations=[RESERVATION]))
    assert cli.main(["budget", "list", "--state", "uncertain", "--provider", "replicate", "--limit", "10"]) == 0
    assert fake.calls == [
        (
            "budget_reservations",
            (),
            {"job_id": None, "state": "uncertain", "provider": "replicate", "month": None, "limit": 10},
        )
    ]
    out = _out(console)
    assert "pred_abc" in out and "uncertain" in out and "replicate" in out

    capsys.readouterr()
    assert cli.main(["budget", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [RESERVATION]


def test_budget_show_human_json_and_error(console, capsys, use_client):  # noqa: F811
    fake = use_client(FakeClient(budget_reservation=RESERVATION))
    assert cli.main(["budget", "show", RESERVATION["id"]]) == 0
    assert fake.calls == [("budget_reservation", (RESERVATION["id"],), {})]
    assert "pred_abc" in _out(console)

    capsys.readouterr()
    assert cli.main(["budget", "show", RESERVATION["id"], "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == RESERVATION

    use_client(FakeClient(budget_reservation=ClientError("budget reservation not found")))
    assert cli.main(["budget", "show", RESERVATION["id"]]) == 1
    assert "not found" in capsys.readouterr().err


def test_budget_reconcile_usd_and_release_never_prompt_with_yes_or_json(monkeypatch, capsys, use_client):  # noqa: F811
    monkeypatch.setattr("builtins.input", lambda _p: (_ for _ in ()).throw(AssertionError("prompted")))
    fake = use_client(FakeClient(budget_reconcile=RECONCILED))
    assert (
        cli.main(
            [
                "budget",
                "reconcile",
                RESERVATION["id"],
                "--usd",
                "0.003",
                "--note",
                "console verified",
                "--yes",
                "--json",
            ]
        )
        == 0
    )
    assert fake.calls == [
        (
            "budget_reconcile",
            (RESERVATION["id"],),
            {"actual_usd": 0.003, "release": False, "note": "console verified"},
        )
    ]
    assert json.loads(capsys.readouterr().out) == RECONCILED

    released = {**RECONCILED, "state": "released", "actual_usd": 0.0, "charged_usd": 0.0}
    fake2 = use_client(FakeClient(budget_reconcile=released))
    assert cli.main(["budget", "reconcile", RESERVATION["id"], "--release", "--note", "unbilled", "--json"]) == 0
    assert fake2.calls == [
        ("budget_reconcile", (RESERVATION["id"],), {"actual_usd": None, "release": True, "note": "unbilled"})
    ]
    assert json.loads(capsys.readouterr().out)["state"] == "released"


@pytest.mark.parametrize(
    "argv",
    [
        ["budget", "reconcile", RESERVATION["id"], "--note", "missing amount"],
        ["budget", "reconcile", RESERVATION["id"], "--usd", "0.01", "--release", "--note", "both"],
        ["budget", "reconcile", RESERVATION["id"], "--usd", "-0.01", "--note", "negative"],
        ["budget", "reconcile", RESERVATION["id"], "--usd", "abc", "--note", "nan"],
    ],
)
def test_budget_reconcile_bad_flags_exit_2(capsys, use_client, argv):  # noqa: F811
    fake = use_client(FakeClient(budget_reconcile=RECONCILED))
    assert cli.main(argv) == 2
    assert fake.calls == []
    assert capsys.readouterr().err


def test_budget_reconcile_client_error_exits_1(capsys, use_client):  # noqa: F811
    use_client(FakeClient(budget_reconcile=ClientError("this reservation is already settled")))
    assert cli.main(["budget", "reconcile", RESERVATION["id"], "--release", "--note", "x", "--yes"]) == 1
    assert "already settled" in capsys.readouterr().err


def test_client_budget_http_methods_roundtrip():
    seen: list[tuple[str, str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, str(request.url), request.content))
        if request.url.path == "/v1/budget/summary":
            return httpx.Response(200, json=SUMMARY)
        if request.url.path == "/v1/budget/reservations":
            return httpx.Response(200, json=[RESERVATION])
        if request.url.path == f"/v1/budget/reservations/{RESERVATION['id']}":
            return httpx.Response(200, json=RESERVATION)
        if request.url.path == f"/v1/budget/reservations/{RESERVATION['id']}/reconcile":
            return httpx.Response(200, json=RECONCILED)
        return httpx.Response(404, json={"detail": "not found"})

    c = Client(ClientConfig("http://api.test", "vs_test"))
    c.http = httpx.Client(
        base_url="http://api.test",
        headers={"Authorization": "Bearer vs_test"},
        transport=httpx.MockTransport(handler),
    )
    try:
        assert c.budget_summary(month="2026-12")["month"] == "2026-12"
        assert c.budget_reservations(state="uncertain", limit=5) == [RESERVATION]
        assert c.budget_reservation(RESERVATION["id"]) == RESERVATION
        assert c.budget_reconcile(RESERVATION["id"], actual_usd=0.003, note="ok") == RECONCILED
    finally:
        c.http.close()

    assert [m for m, _, _ in seen] == ["GET", "GET", "GET", "POST"]
    assert "month=2026-12" in seen[0][1]
    assert "state=uncertain" in seen[1][1]
    assert json.loads(seen[3][2]) == {"release": False, "note": "ok", "actual_usd": 0.003}
