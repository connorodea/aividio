"""GraphQL parity and MCP integration tests for VS-10-001 team workspaces."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime

import anyio
import pytest

from video_studio import api as api_mod
from video_studio import team_api
from video_studio.auth import SESSION_COOKIE_NAME
from video_studio.client import Client, ClientConfig
from video_studio.config import get_settings
from video_studio.db import Tenant, session_scope
from video_studio.gql.team import AuthSession, OidcConfig, TeamInvite, TeamMember, TeamWorkspace
from video_studio.ratelimit import MemoryRateLimiter

NOW = datetime(2026, 12, 10, tzinfo=UTC)


class _FutureWorkspace(team_api.TeamWorkspaceOut):
    future_field: str = "x"


class _FutureMember(team_api.TeamMemberOut):
    future_field: str = "x"


class _FutureInvite(team_api.TeamInviteOut):
    future_field: str = "x"


class _FutureSession(team_api.AuthSessionOut):
    future_field: str = "x"


class _FutureOidc(team_api.OidcConfigOut):
    future_field: str = "x"


def test_team_graphql_types_ignore_extra_rest_fields():
    tid = uuid.uuid4()
    uid = uuid.uuid4()
    ws = TeamWorkspace.of(
        _FutureWorkspace(
            tenant_id=tid,
            name="Acme",
            plan="business",
            billing_status="active",
            role="owner",
            member_count=2,
            pending_invite_count=1,
            active_session_count=1,
            oidc_configured=True,
            oidc_enabled=True,
            oidc_slug="acme",
        )
    )
    assert ws.tenant_id == tid and ws.member_count == 2

    mem = TeamMember.of(
        _FutureMember(
            id=uuid.uuid4(),
            user_id=uid,
            email="a@acme.com",
            display_name="A",
            role="owner",
            email_verified=True,
            created_at=NOW,
            updated_at=NOW,
        )
    )
    assert mem.user_id == uid and mem.role == "owner"

    inv = TeamInvite.of(
        _FutureInvite(
            id=uuid.uuid4(),
            tenant_id=tid,
            email="b@acme.com",
            role="editor",
            status="pending",
            invited_by_user_id=uid,
            created_at=NOW,
            expires_at=NOW,
            accepted_at=None,
            revoked_at=None,
        )
    )
    assert inv.status == "pending"

    sess = AuthSession.of(
        _FutureSession(
            id=uuid.uuid4(),
            tenant_id=tid,
            user_id=uid,
            email="a@acme.com",
            role="owner",
            auth_method="password",
            user_agent="ua",
            ip_address="127.0.0.1",
            created_at=NOW,
            last_seen_at=NOW,
            expires_at=NOW,
            revoked_at=None,
            active=True,
            current=True,
        )
    )
    assert sess.active is True

    oidc = OidcConfig.of(
        _FutureOidc(
            id=uuid.uuid4(),
            tenant_id=tid,
            slug="acme",
            issuer="https://idp.acme.com",
            client_id="cid",
            has_client_secret=True,
            authorization_endpoint=None,
            token_endpoint=None,
            jwks_uri=None,
            userinfo_endpoint=None,
            scopes="openid email profile",
            allowed_domains=["acme.com"],
            default_role="viewer",
            auto_provision=True,
            enabled=True,
            callback_url="https://studio.aividio.com/auth/oidc/acme/callback",
            created_at=NOW,
            updated_at=NOW,
        )
    )
    assert oidc.slug == "acme" and oidc.has_client_secret is True


@pytest.mark.db
def test_team_graphql_queries_mutations_rbac_and_mcp_tools(client, monkeypatch):
    monkeypatch.setattr(api_mod, "_LIMITER", MemoryRateLimiter())

    # Provision an active business owner and invite a viewer.
    owner_email = f"gql-owner-{uuid.uuid4().hex[:8]}@example.com"
    assert client.post("/v1/auth/signup", json={"email": owner_email, "password": "owner-pass-123"}).status_code == 202
    login = client.post(
        "/v1/auth/login", json={"email": owner_email, "password": "owner-pass-123", "mint_api_key": True}
    )
    assert login.status_code == 200
    tid = login.json()["tenant_id"]
    owner_headers = {"Authorization": f"Bearer {login.json()['api_key']}"}
    with session_scope() as db:
        t = db.get(Tenant, uuid.UUID(tid))
        t.plan = "business"
        t.billing_status = "active"

    viewer_email = f"gql-viewer-{uuid.uuid4().hex[:8]}@example.com"
    inv = client.post("/v1/team/invites", json={"email": viewer_email, "role": "viewer"}, headers=owner_headers)
    assert inv.status_code == 201
    acc = client.post(
        "/v1/auth/invites/accept",
        json={"token": inv.json()["invite_token"], "password": "viewer-pass-123", "mint_api_key": True},
    )
    assert acc.status_code == 200
    viewer_uid = acc.json()["user_id"]
    viewer_headers = {"Authorization": f"Bearer {acc.json()['api_key']}"}
    viewer_session = acc.cookies.get(SESSION_COOKIE_NAME)
    client.cookies.clear()

    # Owner GraphQL query works.
    gql_q = """
    query {
      teamWorkspace { name plan role memberCount activeSessionCount }
      teamMembers { userId email role }
      authSessions { id role active }
    }
    """
    r_q = client.post("/v1/graphql", json={"query": gql_q}, headers=owner_headers)
    assert r_q.status_code == 200, r_q.text
    gql_data = r_q.json()["data"]
    assert gql_data["teamWorkspace"]["role"] == "owner"
    assert gql_data["teamWorkspace"]["memberCount"] == 2
    assert len(gql_data["teamMembers"]) == 2
    assert len(gql_data["authSessions"]) >= 2

    # Viewer can run GraphQL queries, but GraphQL mutations are rejected with FORBIDDEN!
    r_vq = client.post(
        "/v1/graphql",
        json={"query": "query { teamWorkspace { role memberCount } teamMembers { email role } }"},
        headers={"Cookie": f"{SESSION_COOKIE_NAME}={viewer_session}", "Origin": get_settings().web_origin},
    )
    assert r_vq.status_code == 200 and r_vq.json()["data"]["teamWorkspace"]["role"] == "viewer"

    r_vm = client.post(
        "/v1/graphql",
        json={"query": f'mutation {{ updateTeamMemberRole(userId: "{viewer_uid}", role: "owner") {{ role }} }}'},
        headers=viewer_headers,
    )
    assert r_vm.status_code == 200
    assert r_vm.json()["errors"][0]["extensions"]["code"] == "FORBIDDEN"

    # Owner updates viewer -> editor via GraphQL mutation.
    r_mut = client.post(
        "/v1/graphql",
        json={
            "query": f'mutation {{ updateTeamMemberRole(userId: "{viewer_uid}", role: "editor") {{ userId role }} }}'
        },
        headers=owner_headers,
    )
    assert r_mut.status_code == 200
    assert r_mut.json()["data"]["updateTeamMemberRole"]["role"] == "editor"

    # Live MCP tool round-trip over the real HTTP API!
    mcp_mod = pytest.importorskip("mcp")
    assert mcp_mod is not None
    from mcp.shared.memory import create_connected_server_and_client_session

    from video_studio.mcp_server import build_server

    def _factory() -> Client:
        cfg = ClientConfig("http://testserver", owner_headers["Authorization"][7:])
        client.headers.update(owner_headers)
        return Client(cfg, http=client)

    server = build_server(_factory)

    async def _run_mcp():
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            ws_res = await session.call_tool("get_team_workspace", {})
            mem_res = await session.call_tool("list_team_members", {})
            sess_res = await session.call_tool("list_auth_sessions", {})
            return ws_res, mem_res, sess_res

    try:
        ws_res, mem_res, sess_res = anyio.run(_run_mcp)
        assert not ws_res.isError
        assert json.loads(ws_res.content[0].text)["member_count"] == 2
        assert len(mem_res.content) == 2
        assert len(sess_res.content) >= 2
    finally:
        client.headers.pop("Authorization", None)
