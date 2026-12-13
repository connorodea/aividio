"""CLI tests for `signup`, `login --email`, `logout`, `auth`, `billing`, and `account` status."""

import json

import httpx

from tests.test_cli_more import FakeClient, _out, console, use_client  # noqa: F401
from video_studio import cli
from video_studio.client import Client, ClientConfig, ClientError


def _mock_client(monkeypatch, handler):
    def _build(cfg: ClientConfig, http=None, **kwargs):
        headers = {"Authorization": f"Bearer {cfg.api_key}"} if cfg.api_key else {}
        return Client(
            cfg,
            http=httpx.Client(base_url=cfg.url, headers=headers, transport=httpx.MockTransport(handler)),
            **kwargs,
        )

    monkeypatch.setattr("video_studio.client.Client", _build)


def test_signup_saves_key_and_prints_payment_url_and_json(tmp_path, monkeypatch, capsys, console):  # noqa: F811
    cfg_path = tmp_path / "config.json"
    monkeypatch.setattr("video_studio.client.CONFIG_PATH", cfg_path)
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, req.url.path, json.loads(req.content)))
        return httpx.Response(
            201,
            json={
                "user_id": "u-1",
                "tenant_id": "t-1",
                "email": "alice@example.com",
                "name": "Alice Studio",
                "email_verified": False,
                "plan": "free",
                "status": "pending_payment",
                "billing_status": "pending_payment",
                "active": False,
                "pricing_url": "https://aividio.com/pricing",
                "api_key": "vs_signup_key_123",
            },
        )

    _mock_client(monkeypatch, handler)
    rc = cli.main(
        [
            "signup",
            "--url",
            "https://api.aividio.com",
            "--email",
            "alice@example.com",
            "--password",
            "secret-pass-1",
            "--name",
            "Alice Studio",
            "--yes",
        ]
    )
    assert rc == 0
    out = _out(console)
    assert "alice@example.com" in out
    assert "pending_payment" in out
    assert "https://aividio.com/pricing" in out
    saved = json.loads(cfg_path.read_text())
    assert saved == {"url": "https://api.aividio.com", "api_key": "vs_signup_key_123"}
    assert seen[0] == (
        "POST",
        "/v1/auth/signup",
        {"email": "alice@example.com", "password": "secret-pass-1", "mint_api_key": True, "name": "Alice Studio"},
    )

    # --json outputs exactly one JSON document on stdout
    capsys.readouterr()
    rc2 = cli.main(
        [
            "signup",
            "--url",
            "https://api.aividio.com",
            "--email",
            "alice@example.com",
            "--password",
            "secret-pass-1",
            "--yes",
            "--json",
        ]
    )
    assert rc2 == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["pricing_url"] == "https://aividio.com/pricing"
    assert payload["api_key"] == "vs_signup_key_123"


def test_signup_202_without_api_key_prints_signin_guidance_and_json(tmp_path, monkeypatch, capsys, console):  # noqa: F811
    cfg_path = tmp_path / "config.json"
    monkeypatch.setattr("video_studio.client.CONFIG_PATH", cfg_path)

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            202,
            json={
                "ok": True,
                "email": "bob@example.com",
                "status": "pending_payment",
                "billing_status": "pending_payment",
                "active": False,
                "pricing_url": "https://aividio.com/pricing",
                "detail": "check your email to verify your account, then sign in to continue",
            },
        )

    _mock_client(monkeypatch, handler)
    rc = cli.main(
        [
            "signup",
            "--url",
            "https://api.aividio.com",
            "--email",
            "bob@example.com",
            "--password",
            "secret-pass-1",
            "--yes",
        ]
    )
    assert rc == 0
    assert not cfg_path.exists()
    out = _out(console)
    assert "bob@example.com" in out
    assert "video-studio login" in out
    assert "https://aividio.com/pricing" in out

    capsys.readouterr()
    rc2 = cli.main(
        [
            "signup",
            "--url",
            "https://api.aividio.com",
            "--email",
            "bob@example.com",
            "--password",
            "secret-pass-1",
            "--yes",
            "--json",
        ]
    )
    assert rc2 == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["config_path"] is None


def test_signup_non_interactive_without_email_or_password_exits_nonzero(capsys):
    assert cli.main(["signup", "--yes"]) == 1
    assert "--email" in capsys.readouterr().err
    assert cli.main(["signup", "--email", "a@b.com", "--yes"]) == 1
    assert "password required" in capsys.readouterr().err


def test_login_email_mints_key_prints_payment_url_and_handles_error(tmp_path, monkeypatch, capsys, console):  # noqa: F811
    cfg_path = tmp_path / "config.json"
    monkeypatch.setattr("video_studio.client.CONFIG_PATH", cfg_path)

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        if body["password"] == "wrong":
            return httpx.Response(401, json={"detail": "invalid email or password"})
        return httpx.Response(
            200,
            json={
                "user_id": "u-1",
                "tenant_id": "t-1",
                "email": body["email"],
                "name": "Alice",
                "plan": "free",
                "status": "pending_payment",
                "billing_status": "pending_payment",
                "active": False,
                "pricing_url": "https://aividio.com/pricing",
                "api_key": "vs_login_key_999",
            },
        )

    _mock_client(monkeypatch, handler)
    rc_bad = cli.main(
        ["login", "--url", "https://api.aividio.com", "--email", "alice@example.com", "--password", "wrong", "--yes"]
    )
    assert rc_bad == 1
    assert "invalid email or password" in capsys.readouterr().err

    rc_ok = cli.main(
        [
            "login",
            "--url",
            "https://api.aividio.com",
            "--email",
            "alice@example.com",
            "--password",
            "right-pass-1",
            "--yes",
        ]
    )
    assert rc_ok == 0
    out = _out(console)
    assert "https://aividio.com/pricing" in out
    assert "pending_payment" in out
    assert json.loads(cfg_path.read_text())["api_key"] == "vs_login_key_999"

    capsys.readouterr()
    rc_json = cli.main(
        [
            "login",
            "--url",
            "https://api.aividio.com",
            "--email",
            "alice@example.com",
            "--password",
            "right-pass-1",
            "--yes",
            "--json",
        ]
    )
    assert rc_json == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["api_key"] == "vs_login_key_999"
    assert parsed["pricing_url"] == "https://aividio.com/pricing"


def test_logout_calls_api_and_removes_config(tmp_path, monkeypatch, capsys):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"url": "https://api.aividio.com", "api_key": "vs_k"}))
    monkeypatch.setattr("video_studio.client.CONFIG_PATH", cfg_path)
    called = []

    def handler(req: httpx.Request) -> httpx.Response:
        called.append((req.method, req.url.path))
        return httpx.Response(200, json={"ok": True})

    _mock_client(monkeypatch, handler)
    assert cli.main(["logout", "--yes", "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert res == {"ok": True, "remote_logout": True, "config_removed": True}
    assert not cfg_path.exists()
    assert called == [("POST", "/v1/auth/logout")]


def test_auth_subcommands_me_verify_reset(monkeypatch, capsys):
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append((req.method, req.url.path))
        if req.url.path == "/v1/auth/me":
            return httpx.Response(
                200,
                json={"tenant_id": "t-1", "email": "a@b.com", "plan": "pro", "status": "active", "active": True},
            )
        if req.url.path == "/v1/auth/verify-email":
            return httpx.Response(200, json={"verified": True, "email": "a@b.com"})
        if req.url.path == "/v1/auth/password-reset/request":
            return httpx.Response(200, json={"ok": True, "detail": "sent"})
        if req.url.path == "/v1/auth/password-reset/confirm":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404, json={"detail": "not found"})

    _mock_client(monkeypatch, handler)
    monkeypatch.setenv("VS_API_URL", "https://api.aividio.com")
    monkeypatch.setenv("VS_API_KEY", "vs_test")

    assert cli.main(["auth", "me", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "active"

    assert cli.main(["auth", "verify-email", "--token", "tok_1234567890123456", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["verified"] is True

    assert cli.main(["auth", "reset-request", "--email", "a@b.com", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    assert (
        cli.main(["auth", "reset-confirm", "--token", "tok_1234567890123456", "--password", "new-pass-123", "--json"])
        == 0
    )
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert calls == [
        ("GET", "/v1/auth/me"),
        ("POST", "/v1/auth/verify-email"),
        ("POST", "/v1/auth/password-reset/request"),
        ("POST", "/v1/auth/password-reset/confirm"),
    ]


def test_billing_subcommands_and_account_402_fallback(monkeypatch, capsys, console, use_client):  # noqa: F811
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/billing/plans":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "pro",
                        "name": "Pro",
                        "lookup_key": "vs_pro_monthly",
                        "limits": {"monthly_render_seconds": 6000, "max_concurrent_jobs": 3},
                    }
                ],
            )
        if req.url.path == "/v1/billing/status":
            return httpx.Response(
                200,
                json={
                    "tenant_id": "t-1",
                    "name": "Acme",
                    "plan": "free",
                    "status": "pending_payment",
                    "active": False,
                    "pricing_url": "https://aividio.com/pricing",
                    "limits": {},
                    "usage": {},
                },
            )
        if req.url.path == "/v1/billing/checkout":
            return httpx.Response(200, json={"url": "https://checkout.stripe.test/s1"})
        if req.url.path == "/v1/billing/portal":
            return httpx.Response(200, json={"url": "https://portal.stripe.test/p1"})
        return httpx.Response(404, json={"detail": "nope"})

    _mock_client(monkeypatch, handler)
    monkeypatch.setenv("VS_API_URL", "https://api.aividio.com")
    monkeypatch.setenv("VS_API_KEY", "vs_test")

    assert cli.main(["billing", "plans", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["id"] == "pro"

    assert cli.main(["billing", "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "pending_payment"

    assert cli.main(["billing", "checkout", "--plan", "pro", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["url"].startswith("https://checkout.stripe.test")

    assert cli.main(["billing", "portal", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["url"].startswith("https://portal.stripe.test")

    # `account` falls back to billing_status when GET /v1/account returns 402 payment_required.
    unpaid = {
        "tenant_id": "t-unpaid",
        "name": "Pending Co",
        "plan": "free",
        "status": "pending_payment",
        "active": False,
        "pricing_url": "https://aividio.com/pricing",
        "limits": {"monthly_render_seconds": 300},
        "usage": {"render_seconds_used": 0},
    }
    use_client(
        FakeClient(
            account=ClientError("HTTP 402: payment required", status=402, code="payment_required"),
            billing_status=unpaid,
        )
    )
    assert cli.main(["account"]) == 0
    out = _out(console)
    assert "Pending Co" in out and "free" in out and "pending_payment" in out and "https://aividio.com/pricing" in out
