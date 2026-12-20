"""CLI tests for `video-studio team`: workspace, members, invites, server-side sessions, and OIDC SSO."""

import json

import httpx

from video_studio import cli
from video_studio.client import Client, ClientConfig


def _mock_client(monkeypatch, handler):
    def _build(cfg: ClientConfig, http=None, **kwargs):
        headers = {"Authorization": f"Bearer {cfg.api_key}"} if cfg.api_key else {}
        return Client(
            cfg,
            http=httpx.Client(base_url=cfg.url, headers=headers, transport=httpx.MockTransport(handler)),
            **kwargs,
        )

    monkeypatch.setattr("video_studio.client.Client", _build)


def test_team_workspace_members_and_invites_cli(monkeypatch, capsys, tmp_path):
    calls: list[tuple[str, str]] = []
    cfg_path = tmp_path / "config.json"
    monkeypatch.setattr("video_studio.client.CONFIG_PATH", cfg_path)
    monkeypatch.setenv("VS_API_URL", "https://api.example")
    monkeypatch.setenv("VS_API_KEY", "vs_test_owner")

    member = {
        "id": "m-1",
        "user_id": "11111111-1111-4111-8111-111111111111",
        "email": "alice@acme.com",
        "display_name": "Alice",
        "role": "editor",
        "email_verified": True,
        "created_at": "2026-12-10T00:00:00Z",
        "updated_at": "2026-12-10T00:00:00Z",
    }
    invite = {
        "id": "22222222-2222-4222-8222-222222222222",
        "tenant_id": "t-1",
        "email": "bob@acme.com",
        "role": "viewer",
        "status": "pending",
        "invited_by_user_id": "u-owner",
        "created_at": "2026-12-10T00:00:00Z",
        "expires_at": "2026-12-17T00:00:00Z",
        "accepted_at": None,
        "revoked_at": None,
    }

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append((req.method, req.url.path))
        if req.url.path == "/v1/team/workspace":
            return httpx.Response(
                200,
                json={
                    "tenant_id": "t-1",
                    "name": "Acme Studio",
                    "plan": "business",
                    "billing_status": "active",
                    "role": "owner",
                    "member_count": 2,
                    "pending_invite_count": 1,
                    "active_session_count": 3,
                    "oidc_configured": False,
                    "oidc_enabled": False,
                    "oidc_slug": None,
                },
            )
        if req.url.path == "/v1/auth/workspaces":
            return httpx.Response(
                200,
                json=[
                    {
                        "tenant_id": "t-1",
                        "name": "Acme Studio",
                        "plan": "business",
                        "billing_status": "active",
                        "role": "owner",
                        "current": True,
                    }
                ],
            )
        if req.url.path == "/v1/team/members":
            return httpx.Response(200, json=[member])
        if req.url.path.startswith("/v1/team/members/"):
            if req.method == "PATCH":
                body = json.loads(req.content)
                return httpx.Response(200, json={**member, "role": body["role"]})
            return httpx.Response(200, json=member)
        if req.url.path == "/v1/team/invites":
            if req.method == "POST":
                return httpx.Response(
                    201,
                    json={
                        **invite,
                        "invite_token": "vsi_secret_invite_token_1234",
                        "invite_url": "https://studio.aividio.com/invites/accept?token=vsi_secret_invite_token_1234",
                    },
                )
            return httpx.Response(200, json=[invite])
        if req.url.path.startswith("/v1/team/invites/"):
            return httpx.Response(200, json={**invite, "status": "revoked" if req.method == "DELETE" else "pending"})
        if req.url.path == "/v1/auth/invites/accept":
            return httpx.Response(
                200,
                json={
                    "tenant_id": "t-1",
                    "name": "Acme Studio",
                    "plan": "business",
                    "status": "active",
                    "billing_status": "active",
                    "active": True,
                    "pricing_url": "https://studio.aividio.com/pricing",
                    "auth_method": "session",
                    "role": "viewer",
                    "user_id": "u-bob",
                    "email": "bob@acme.com",
                    "email_verified": True,
                    "api_key": "vs_bob_viewer_key",
                },
            )
        return httpx.Response(404, json={"detail": "not found"})

    _mock_client(monkeypatch, handler)

    assert cli.main(["team", "workspace", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["member_count"] == 2

    assert cli.main(["team", "workspaces", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["current"] is True

    assert cli.main(["team", "members", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["email"] == "alice@acme.com"

    assert cli.main(["team", "members", "show", member["user_id"], "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["role"] == "editor"

    assert cli.main(["team", "members", "set-role", member["user_id"], "--role", "viewer", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["role"] == "viewer"

    assert cli.main(["team", "members", "remove", member["user_id"], "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["user_id"] == member["user_id"]

    assert cli.main(["team", "invites", "create", "--email", "bob@acme.com", "--role", "viewer", "--json"]) == 0
    created_inv = json.loads(capsys.readouterr().out)
    assert created_inv["invite_token"] == "vsi_secret_invite_token_1234"

    assert cli.main(["team", "invites", "list", "--status", "pending", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["email"] == "bob@acme.com"

    assert cli.main(["team", "invites", "show", invite["id"], "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == invite["id"]

    assert cli.main(["team", "invites", "revoke", invite["id"], "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "revoked"

    assert (
        cli.main(
            [
                "team",
                "invites",
                "accept",
                "--token",
                "vsi_secret_invite_token_1234",
                "--password",
                "bob-pass-123",
                "--mint-api-key",
                "--yes",
                "--json",
            ]
        )
        == 0
    )
    accepted = json.loads(capsys.readouterr().out)
    assert accepted["role"] == "viewer"
    assert json.loads(cfg_path.read_text())["api_key"] == "vs_bob_viewer_key"

    assert ("POST", "/v1/team/invites") in calls
    assert ("POST", "/v1/auth/invites/accept") in calls


def test_team_sessions_and_sso_cli_and_errors(monkeypatch, capsys):
    monkeypatch.setenv("VS_API_URL", "https://api.example")
    monkeypatch.setenv("VS_API_KEY", "vs_test_owner")

    sess = {
        "id": "33333333-3333-4333-8333-333333333333",
        "tenant_id": "t-1",
        "user_id": "u-1",
        "email": "owner@acme.com",
        "role": "owner",
        "auth_method": "api_key",
        "user_agent": "cli",
        "ip_address": "127.0.0.1",
        "created_at": "2026-12-10T00:00:00Z",
        "last_seen_at": "2026-12-10T00:00:00Z",
        "expires_at": "2026-12-17T00:00:00Z",
        "revoked_at": None,
        "active": True,
        "current": True,
    }
    oidc = {
        "id": "44444444-4444-4444-8444-444444444444",
        "tenant_id": "t-1",
        "slug": "acme-sso",
        "issuer": "https://idp.acme.com",
        "client_id": "vs-client",
        "has_client_secret": True,
        "authorization_endpoint": None,
        "token_endpoint": None,
        "jwks_uri": None,
        "userinfo_endpoint": None,
        "scopes": "openid email profile",
        "allowed_domains": ["acme.com"],
        "default_role": "editor",
        "auto_provision": True,
        "enabled": True,
        "callback_url": "https://studio.aividio.com/auth/oidc/acme-sso/callback",
        "created_at": "2026-12-10T00:00:00Z",
        "updated_at": "2026-12-10T00:00:00Z",
    }

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/auth/sessions":
            if req.method == "POST":
                return httpx.Response(201, json=sess)
            return httpx.Response(200, json=[sess])
        if req.url.path == "/v1/auth/sessions/revoke-all":
            return httpx.Response(200, json={"ok": True, "revoked": 2})
        if req.url.path.startswith("/v1/auth/sessions/"):
            return httpx.Response(200, json={**sess, "active": False})
        if req.url.path == "/v1/team/sso/oidc":
            if req.method == "DELETE":
                return httpx.Response(204)
            if req.method == "PUT":
                body = json.loads(req.content)
                if body["slug"] == "forbidden-plan":
                    return httpx.Response(403, json={"detail": "OIDC SSO requires the business plan"})
                return httpx.Response(200, json=oidc)
            return httpx.Response(200, json=oidc)
        if req.url.path == "/v1/auth/oidc/acme-sso/start":
            return httpx.Response(
                200,
                json={
                    "authorization_url": "https://idp.acme.com/auth?state=abc",
                    "state": "abc",
                    "expires_at": "2026-12-10T00:10:00Z",
                    "slug": "acme-sso",
                },
            )
        return httpx.Response(404, json={"detail": "not found"})

    _mock_client(monkeypatch, handler)

    assert cli.main(["team", "sessions", "create", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["auth_method"] == "api_key"

    assert cli.main(["team", "sessions", "list", "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)) == 1

    assert cli.main(["team", "sessions", "revoke", sess["id"], "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["active"] is False

    assert cli.main(["team", "sessions", "revoke-all", "--all-tenant", "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["revoked"] == 2

    assert (
        cli.main(
            [
                "team",
                "sso",
                "set",
                "--slug",
                "acme-sso",
                "--issuer",
                "https://idp.acme.com",
                "--client-id",
                "vs-client",
                "--client-secret",
                "super-secret",
                "--allowed-domain",
                "acme.com",
                "--default-role",
                "editor",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["has_client_secret"] is True

    assert cli.main(["team", "sso", "show", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["slug"] == "acme-sso"

    assert cli.main(["team", "sso", "start", "--slug", "acme-sso", "--json"]) == 0
    assert "authorization_url" in json.loads(capsys.readouterr().out)

    assert cli.main(["team", "sso", "delete", "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["deleted"] is True

    # Negative: 403 exits non-zero (semantic exit code 3 for auth/forbidden)
    rc_err = cli.main(
        [
            "team",
            "sso",
            "set",
            "--slug",
            "forbidden-plan",
            "--issuer",
            "https://idp.acme.com",
            "--client-id",
            "vs-client",
            "--json",
        ]
    )
    assert rc_err == 3
    err_lines = [line for line in capsys.readouterr().err.splitlines() if line.strip()]
    err_payload = json.loads(err_lines[-1])
    assert err_payload["status"] == 403
