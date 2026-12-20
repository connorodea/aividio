"""End-to-end integration tests for VS-10-001 team workspaces:
- Email login + owner/editor/viewer RBAC enforcement
- Email invitations (create, list, revoke, expire, atomic single-use acceptance)
- Member role changes, last-owner protection, member removal revoking sessions
- Server-side sessions replacing API-key cookies (exchange, list, revoke, revoke-all, key-revocation propagation)
- Multi-workspace switching
- Strict cross-tenant isolation (another tenant's key gets 404, never 403, for every new resource)
"""

from __future__ import annotations

import logging
import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from video_studio import api as api_mod
from video_studio import team_api as team_api_mod
from video_studio.auth import SESSION_COOKIE_NAME, deliver_auth_email
from video_studio.config import get_settings
from video_studio.db import ApiKey, TeamInvite, Tenant, hash_key, session_scope, utcnow
from video_studio.ratelimit import MemoryRateLimiter

pytestmark = pytest.mark.db


@pytest.fixture(autouse=True)
def _fresh_rate_limiter(monkeypatch):
    monkeypatch.setattr(api_mod, "_LIMITER", MemoryRateLimiter())
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)


@pytest.fixture
def captured_team_emails(monkeypatch):
    sent: list[dict] = []
    real_deliver = deliver_auth_email

    def _capture(settings, *, kind: str, to_email: str, link: str, user_id=None) -> str:
        sent.append({"kind": kind, "to_email": to_email, "link": link, "user_id": str(user_id)})
        return real_deliver(settings, kind=kind, to_email=to_email, link=link, user_id=user_id)

    monkeypatch.setattr(team_api_mod, "deliver_auth_email", _capture)
    return sent


def _email(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}@example.com"


def _cookie_hdr(raw: str, *, csrf: bool = False) -> dict[str, str]:
    hdrs = {"Cookie": f"{SESSION_COOKIE_NAME}={raw}"}
    if csrf:
        hdrs["Origin"] = get_settings().web_origin
    return hdrs


def _signup_active_owner(client, *, prefix: str = "owner", plan: str = "business") -> dict:
    email = _email(prefix)
    pw = "owner-password-123"
    assert (
        client.post("/v1/auth/signup", json={"email": email, "password": pw, "name": f"{prefix}-ws"}).status_code == 202
    )
    login = client.post("/v1/auth/login", json={"email": email, "password": pw, "mint_api_key": True})
    assert login.status_code == 200
    body = login.json()
    raw_cookie = login.cookies.get(SESSION_COOKIE_NAME)
    client.cookies.clear()
    with session_scope() as db:
        tenant = db.get(Tenant, uuid.UUID(body["tenant_id"]))
        tenant.plan = plan
        tenant.billing_status = "active"
    return {
        "email": email,
        "password": pw,
        "tenant_id": body["tenant_id"],
        "user_id": body["user_id"],
        "api_key": body["api_key"],
        "headers": {"Authorization": f"Bearer {body['api_key']}"},
        "session": raw_cookie,
    }


def test_team_invite_lifecycle_rbac_and_last_owner_guard(client, captured_team_emails, caplog):
    owner = _signup_active_owner(client, prefix="rbac-owner")

    # Owner workspace summary reflects live DB counts (1 member, 0 invites, >=1 session).
    ws = client.get("/v1/team/workspace", headers=owner["headers"])
    assert ws.status_code == 200
    ws_data = ws.json()
    assert ws_data["role"] == "owner"
    assert ws_data["member_count"] == 1
    assert ws_data["pending_invite_count"] == 0
    assert ws_data["active_session_count"] >= 1

    # Invite an editor and a viewer by email; verify invite token/email never logged.
    editor_email = _email("editor")
    viewer_email = _email("viewer")
    with caplog.at_level(logging.DEBUG, logger="video_studio.auth"):
        inv_e = client.post(
            "/v1/team/invites",
            json={"email": editor_email, "role": "editor"},
            headers=owner["headers"],
        )
    assert inv_e.status_code == 201, inv_e.text
    inv_e_data = inv_e.json()
    assert inv_e_data["role"] == "editor"
    assert inv_e_data["status"] == "pending"
    assert inv_e_data["invite_token"].startswith("vsi_")
    assert inv_e_data["invite_token"] not in caplog.text
    assert editor_email not in caplog.text
    assert len(captured_team_emails) == 1
    assert captured_team_emails[0]["kind"] == "team_invite"
    assert re.search(r"invites/accept\?token=vsi_", captured_team_emails[0]["link"])

    # Duplicate pending invite is rejected with 409.
    dup_inv = client.post(
        "/v1/team/invites",
        json={"email": editor_email.upper(), "role": "viewer"},
        headers=owner["headers"],
    )
    assert dup_inv.status_code == 409

    # Invite viewer as well.
    inv_v = client.post(
        "/v1/team/invites",
        json={"email": viewer_email, "role": "viewer"},
        headers=owner["headers"],
    )
    assert inv_v.status_code == 201
    inv_v_token = inv_v.json()["invite_token"]

    # Listing invites never exposes raw token or token_hash.
    listed_invites = client.get("/v1/team/invites?status=pending", headers=owner["headers"])
    assert listed_invites.status_code == 200
    assert len(listed_invites.json()) == 2
    assert inv_e_data["invite_token"] not in listed_invites.text

    # Accepting without password for a brand-new user returns 422 without burning the token.
    no_pw = client.post("/v1/auth/invites/accept", json={"token": inv_e_data["invite_token"]})
    assert no_pw.status_code == 422

    # Editor accepts invite -> gets server-side session cookie AND role-scoped API key.
    acc_e = client.post(
        "/v1/auth/invites/accept",
        json={
            "token": inv_e_data["invite_token"],
            "password": "editor-password-1",
            "display_name": "Ed Editor",
            "mint_api_key": True,
        },
    )
    assert acc_e.status_code == 200, acc_e.text
    ed_body = acc_e.json()
    assert ed_body["role"] == "editor"
    assert ed_body["tenant_id"] == owner["tenant_id"]
    assert ed_body["email"] == editor_email
    ed_session = acc_e.cookies.get(SESSION_COOKIE_NAME)
    client.cookies.clear()
    ed_headers = {"Authorization": f"Bearer {ed_body['api_key']}"}
    assert ed_session

    # Reusing accepted invite token fails with 400.
    assert (
        client.post(
            "/v1/auth/invites/accept",
            json={"token": inv_e_data["invite_token"], "password": "another-password-1"},
        ).status_code
        == 400
    )

    # Viewer accepts invite -> gets server-side session cookie.
    acc_v = client.post(
        "/v1/auth/invites/accept",
        json={"token": inv_v_token, "password": "viewer-password-1", "mint_api_key": True},
    )
    assert acc_v.status_code == 200
    vw_body = acc_v.json()
    assert vw_body["role"] == "viewer"
    vw_session = acc_v.cookies.get(SESSION_COOKIE_NAME)
    client.cookies.clear()
    vw_headers = {"Authorization": f"Bearer {vw_body['api_key']}"}

    # --- RBAC enforcement matrix ---
    # Viewer: GET works (jobs, team members, auth/me, sessions), mutations return 403!
    assert client.get("/v1/jobs", headers=_cookie_hdr(vw_session)).status_code == 200
    assert client.get("/v1/team/members", headers=_cookie_hdr(vw_session)).status_code == 200
    me_v = client.get("/v1/auth/me", headers=_cookie_hdr(vw_session))
    assert me_v.status_code == 200 and me_v.json()["role"] == "viewer"

    for resp in (
        client.post("/v1/jobs", json={"topic": "viewer cannot create"}, headers=vw_headers),
        client.post("/v1/jobs", json={"topic": "viewer cookie"}, headers=_cookie_hdr(vw_session, csrf=True)),
        client.post("/v1/team/invites", json={"email": _email("x"), "role": "viewer"}, headers=vw_headers),
        client.post("/v1/keys", headers=vw_headers),
        client.patch(f"/v1/team/members/{ed_body['user_id']}", json={"role": "owner"}, headers=vw_headers),
    ):
        assert resp.status_code == 403, f"expected 403 for viewer, got {resp.status_code}: {resp.text}"

    # Editor: can create jobs & view members, CANNOT invite, change roles, remove members, or mint API keys!
    ed_job = client.post("/v1/jobs", json={"topic": "editor can render videos"}, headers=ed_headers)
    assert ed_job.status_code == 202
    assert client.get("/v1/team/members", headers=ed_headers).status_code == 200

    for resp in (
        client.post("/v1/team/invites", json={"email": _email("y"), "role": "viewer"}, headers=ed_headers),
        client.get("/v1/team/invites", headers=ed_headers),
        client.patch(f"/v1/team/members/{vw_body['user_id']}", json={"role": "editor"}, headers=ed_headers),
        client.delete(f"/v1/team/members/{vw_body['user_id']}", headers=ed_headers),
        client.post("/v1/keys", headers=ed_headers),
        client.post("/v1/billing/checkout", json={"plan": "pro"}, headers=ed_headers),
    ):
        assert resp.status_code == 403, f"expected 403 for editor, got {resp.status_code}: {resp.text}"

    # Owner: cannot demote or remove the last owner (409).
    assert (
        client.patch(
            f"/v1/team/members/{owner['user_id']}", json={"role": "editor"}, headers=owner["headers"]
        ).status_code
        == 409
    )
    assert client.delete(f"/v1/team/members/{owner['user_id']}", headers=owner["headers"]).status_code == 409

    # Owner promotes editor -> viewer, then removes viewer -> viewer's session AND user-bound API key immediately fail!
    upd = client.patch(
        f"/v1/team/members/{ed_body['user_id']}",
        json={"role": "viewer", "display_name": "Ed ReadOnly"},
        headers=owner["headers"],
    )
    assert upd.status_code == 200 and upd.json()["role"] == "viewer" and upd.json()["display_name"] == "Ed ReadOnly"
    # Editor's existing browser session now enforces viewer read-only immediately!
    assert (
        client.post(
            "/v1/jobs", json={"topic": "demoted cannot write"}, headers=_cookie_hdr(ed_session, csrf=True)
        ).status_code
        == 403
    )

    rem = client.delete(f"/v1/team/members/{vw_body['user_id']}", headers=owner["headers"])
    assert rem.status_code == 200
    assert client.get("/v1/auth/me", headers=_cookie_hdr(vw_session)).status_code == 401
    assert client.get("/v1/jobs", headers=vw_headers).status_code == 401


def test_invite_revocation_expiry_and_atomic_concurrent_accept(client, monkeypatch):
    monkeypatch.setattr(api_mod, "_LIMITER", False)
    owner = _signup_active_owner(client, prefix="inv-conc")

    # 1) Revoked invite cannot be accepted.
    r1 = client.post("/v1/team/invites", json={"email": _email("rev"), "role": "editor"}, headers=owner["headers"])
    assert r1.status_code == 201
    inv1_id = r1.json()["id"]
    inv1_tok = r1.json()["invite_token"]
    rev = client.delete(f"/v1/team/invites/{inv1_id}", headers=owner["headers"])
    assert rev.status_code == 200 and rev.json()["status"] == "revoked"
    assert (
        client.post("/v1/auth/invites/accept", json={"token": inv1_tok, "password": "password-1234"}).status_code == 400
    )

    # 2) Expired invite reports status=expired and cannot be accepted.
    r2 = client.post("/v1/team/invites", json={"email": _email("exp"), "role": "viewer"}, headers=owner["headers"])
    assert r2.status_code == 201
    inv2_id = r2.json()["id"]
    inv2_tok = r2.json()["invite_token"]
    with session_scope() as db:
        inv_row = db.get(TeamInvite, uuid.UUID(inv2_id))
        inv_row.expires_at = utcnow() - timedelta(minutes=5)
    got2 = client.get(f"/v1/team/invites/{inv2_id}", headers=owner["headers"])
    assert got2.status_code == 200 and got2.json()["status"] == "expired"
    assert (
        client.post("/v1/auth/invites/accept", json={"token": inv2_tok, "password": "password-1234"}).status_code == 400
    )

    # 3) Concurrent acceptance of one valid invite token allows strictly one winner.
    r3 = client.post("/v1/team/invites", json={"email": _email("race"), "role": "editor"}, headers=owner["headers"])
    assert r3.status_code == 201
    inv3_tok = r3.json()["invite_token"]
    workers = 6
    barrier = threading.Barrier(workers)

    def _accept(idx: int) -> int:
        with TestClient(api_mod.app) as c:
            barrier.wait(timeout=10)
            return c.post(
                "/v1/auth/invites/accept",
                json={"token": inv3_tok, "password": f"race-pass-{idx}"},
            ).status_code

    with ThreadPoolExecutor(max_workers=workers) as pool:
        codes = list(pool.map(_accept, range(workers)))
    assert sorted(codes) == [200] + [400] * (workers - 1)


def test_server_side_sessions_replace_api_key_cookie_and_multi_workspace_switch(client, make_tenant):
    # Exchange a Bearer API key for a server-side vs_session cookie (no raw API key in cookie!).
    tid, bearer = make_tenant("sess-exchange", plan="business")
    ex = client.post("/v1/auth/sessions", headers=bearer)
    assert ex.status_code == 201, ex.text
    sess_data = ex.json()
    assert sess_data["auth_method"] == "api_key"
    assert sess_data["active"] is True
    assert sess_data["current"] is True
    raw_sess = ex.cookies.get(SESSION_COOKIE_NAME)
    client.cookies.clear()
    assert raw_sess and raw_sess.startswith("vss_")
    # Raw API key must never appear in the Set-Cookie header or response body.
    raw_key = bearer["Authorization"].removeprefix("Bearer ")
    assert raw_key not in ex.text
    assert raw_key not in (ex.headers.get("set-cookie") or "")

    # Server-side session cookie authenticates dashboard API calls (with CSRF check on mutations).
    assert client.get("/v1/jobs", headers=_cookie_hdr(raw_sess)).status_code == 200
    assert client.post("/v1/jobs", json={"topic": "no csrf"}, headers=_cookie_hdr(raw_sess)).status_code == 403
    assert (
        client.post("/v1/jobs", json={"topic": "with csrf"}, headers=_cookie_hdr(raw_sess, csrf=True)).status_code
        == 202
    )

    # Listing sessions shows the active server-side session without exposing token material.
    listed = client.get("/v1/auth/sessions", headers=_cookie_hdr(raw_sess))
    assert listed.status_code == 200
    assert any(s["id"] == sess_data["id"] and s["current"] is True for s in listed.json())
    assert raw_sess not in listed.text

    # Revoking the underlying API key immediately invalidates any server-side session minted from it!
    with session_scope() as db:
        key_row = db.execute(select(ApiKey).where(ApiKey.key_hash == hash_key(raw_key))).scalar_one()
        key_row.revoked_at = utcnow()
    assert client.get("/v1/jobs", headers=_cookie_hdr(raw_sess)).status_code == 401

    # Multi-workspace switching: user belongs to Workspace A (owner) and Workspace B (editor).
    owner_a = _signup_active_owner(client, prefix="multi-a")
    owner_b = _signup_active_owner(client, prefix="multi-b")
    inv = client.post(
        "/v1/team/invites",
        json={"email": owner_a["email"], "role": "editor"},
        headers=owner_b["headers"],
    )
    assert inv.status_code == 201
    # Existing user accepts invite into Workspace B with their own password.
    acc = client.post(
        "/v1/auth/invites/accept",
        json={"token": inv.json()["invite_token"], "password": owner_a["password"]},
    )
    assert acc.status_code == 200 and acc.json()["tenant_id"] == owner_b["tenant_id"] and acc.json()["role"] == "editor"
    sess_b = acc.cookies.get(SESSION_COOKIE_NAME)
    client.cookies.clear()

    # Workspaces list shows both A (owner) and B (editor, current=True).
    ws_list = client.get("/v1/auth/workspaces", headers=_cookie_hdr(sess_b))
    assert ws_list.status_code == 200
    by_tid = {w["tenant_id"]: w for w in ws_list.json()}
    assert by_tid[owner_a["tenant_id"]]["role"] == "owner" and by_tid[owner_a["tenant_id"]]["current"] is False
    assert by_tid[owner_b["tenant_id"]]["role"] == "editor" and by_tid[owner_b["tenant_id"]]["current"] is True

    # Switching back to Workspace A rotates the server-side session (old cookie revoked!).
    sw = client.post(
        "/v1/auth/sessions/switch",
        json={"tenant_id": owner_a["tenant_id"]},
        headers=_cookie_hdr(sess_b, csrf=True),
    )
    assert sw.status_code == 200
    assert sw.json()["tenant_id"] == owner_a["tenant_id"]
    assert sw.json()["role"] == "owner"
    sess_a_new = sw.cookies.get(SESSION_COOKIE_NAME)
    client.cookies.clear()
    assert sess_a_new != sess_b
    assert client.get("/v1/auth/me", headers=_cookie_hdr(sess_b)).status_code == 401
    assert client.get("/v1/auth/me", headers=_cookie_hdr(sess_a_new)).json()["role"] == "owner"

    # Revoke-all revokes the rotated session cleanly.
    rev_all = client.post("/v1/auth/sessions/revoke-all", headers=_cookie_hdr(sess_a_new, csrf=True))
    assert rev_all.status_code == 200 and rev_all.json()["revoked"] >= 1
    assert client.get("/v1/auth/me", headers=_cookie_hdr(sess_a_new)).status_code == 401


def test_cross_tenant_isolation_returns_404_never_403_for_every_team_resource(client):
    tenant_a = _signup_active_owner(client, prefix="iso-a", plan="business")
    tenant_b = _signup_active_owner(client, prefix="iso-b", plan="business")

    # Tenant A creates an invite, a session, and an OIDC provider.
    inv_a = client.post(
        "/v1/team/invites",
        json={"email": _email("secret-a"), "role": "editor"},
        headers=tenant_a["headers"],
    )
    assert inv_a.status_code == 201
    inv_a_id = inv_a.json()["id"]

    sess_a = client.post("/v1/auth/sessions", headers=tenant_a["headers"])
    assert sess_a.status_code == 201
    sess_a_id = sess_a.json()["id"]

    oidc_a = client.put(
        "/v1/team/sso/oidc",
        json={
            "slug": f"acme-iso-{uuid.uuid4().hex[:6]}",
            "issuer": "https://idp.acme-iso.example.com",
            "client_id": "client-a",
            "client_secret": "top-secret-a",
        },
        headers=tenant_a["headers"],
    )
    assert oidc_a.status_code == 200

    # Tenant B must receive 404 (never 403!) for every Tenant A resource.
    for resp in (
        client.get(f"/v1/team/members/{tenant_a['user_id']}", headers=tenant_b["headers"]),
        client.patch(f"/v1/team/members/{tenant_a['user_id']}", json={"role": "viewer"}, headers=tenant_b["headers"]),
        client.delete(f"/v1/team/members/{tenant_a['user_id']}", headers=tenant_b["headers"]),
        client.get(f"/v1/team/invites/{inv_a_id}", headers=tenant_b["headers"]),
        client.delete(f"/v1/team/invites/{inv_a_id}", headers=tenant_b["headers"]),
        client.delete(f"/v1/auth/sessions/{sess_a_id}", headers=tenant_b["headers"]),
        client.get("/v1/team/sso/oidc", headers=tenant_b["headers"]),
        client.delete("/v1/team/sso/oidc", headers=tenant_b["headers"]),
        client.post(
            "/v1/auth/sessions/switch",
            json={"tenant_id": tenant_a["tenant_id"]},
            headers=_cookie_hdr(tenant_b["session"], csrf=True),
        ),
    ):
        assert resp.status_code == 404, f"expected 404 for cross-tenant access, got {resp.status_code}: {resp.text}"

    # Tenant B list endpoints never leak Tenant A's members, invites, or sessions.
    assert tenant_a["email"] not in client.get("/v1/team/members", headers=tenant_b["headers"]).text
    assert inv_a_id not in client.get("/v1/team/invites", headers=tenant_b["headers"]).text
    assert sess_a_id not in client.get("/v1/auth/sessions", headers=tenant_b["headers"]).text
