"""CLI tests for Whop-style `video-studio billing plans|usage|topup|checkout` (VS-10-002)."""

from __future__ import annotations

import json
import webbrowser

import httpx
import pytest

from tests.test_cli_more import _out, console  # noqa: F401
from video_studio import cli, cli_output
from video_studio.client import Client, ClientConfig


def _mock_http(monkeypatch, handler):
    def _build(cfg: ClientConfig, http=None, **kwargs):
        headers = {"Authorization": f"Bearer {cfg.api_key}"} if cfg.api_key else {}
        return Client(
            cfg,
            http=httpx.Client(base_url=cfg.url, headers=headers, transport=httpx.MockTransport(handler)),
            **kwargs,
        )

    monkeypatch.setattr("video_studio.client.Client", _build)
    monkeypatch.setenv("VS_API_URL", "https://api.aividio.test")
    monkeypatch.setenv("VS_API_KEY", "vs_test_billing_key")


SAMPLE_PLANS = [
    {
        "id": "free",
        "kind": "subscription",
        "plan": "free",
        "provider": "polar",
        "name": "Free",
        "price_display": "$0",
        "interval": "month",
        "checkout_enabled": False,
        "limits": {"monthly_render_seconds": 300, "max_concurrent_jobs": 1, "max_export_resolution": "1080p"},
        "entitlements": {"included_ai_credits": 10, "unlimited_renders": False, "byok": False},
    },
    {
        "id": "creator",
        "kind": "subscription",
        "plan": "creator",
        "provider": "polar",
        "name": "Creator",
        "price_display": "$29",
        "interval": "month",
        "checkout_enabled": True,
        "limits": {"monthly_render_seconds": 3600, "max_concurrent_jobs": 2, "max_export_resolution": "1080p"},
        "entitlements": {"included_ai_credits": 450, "unlimited_renders": False, "byok": False},
    },
    {
        "id": "topup_s",
        "kind": "topup",
        "plan": None,
        "pack_id": "topup_s",
        "provider": "polar",
        "name": "Top-Up S (Starter)",
        "price_display": "$19",
        "interval": "one_time",
        "checkout_enabled": True,
        "credits": 400,
        "bonus_render_minutes": 30,
        "limits": {"monthly_render_seconds": 1800, "max_concurrent_jobs": 0, "max_export_resolution": "2160p"},
        "entitlements": {"included_ai_credits": 400},
    },
    {
        "id": "self_hosted",
        "kind": "license",
        "plan": "self_hosted",
        "provider": "polar",
        "name": "Self-Hosted Commercial License",
        "price_display": "$299",
        "interval": "year",
        "checkout_enabled": True,
        "limits": {"monthly_render_seconds": 360000, "max_concurrent_jobs": 10, "max_export_resolution": "2160p"},
        "entitlements": {"included_ai_credits": 0, "unlimited_renders": True, "byok": True},
    },
]

SAMPLE_USAGE = {
    "tenant_id": "11111111-1111-4111-8111-111111111111",
    "name": "Acme Studio",
    "plan": "creator",
    "provider": "polar",
    "polar_env": "sandbox",
    "billing_status": "active",
    "active": True,
    "pricing_url": "https://aividio.test/pricing",
    "upgrade_url": "https://aividio.test/pricing",
    "topup_url": "https://aividio.test/pricing#topups",
    "month": "2026-12",
    "render": {
        "used_seconds": 120,
        "plan_limit_seconds": 3600,
        "topup_bonus_seconds": 1800,
        "effective_limit_seconds": 5400,
        "remaining_seconds": 5280,
        "unlimited": False,
        "jobs_running": 1,
        "max_concurrent_jobs": 2,
    },
    "ai_credits": {
        "plan_included_credits": 450,
        "topup_credits_balance": 400,
        "effective_limit_credits": 850,
        "used_credits": 25.5,
        "used_usd": 0.255,
        "remaining_credits": 824.5,
        "byok": False,
    },
    "topups": {
        "active_credits": 400,
        "active_usd": 4.0,
        "active_bonus_render_seconds": 1800,
        "entries_count": 1,
        "ledger": [
            {
                "id": "22222222-2222-4222-8222-222222222222",
                "provider": "polar",
                "external_order_id": "ord_abc",
                "entry_type": "topup_grant",
                "pack_id": "topup_s",
                "credits_delta": 400,
                "ai_allowance_usd": 4.0,
                "bonus_render_seconds": 1800,
                "expires_at": "2027-12-14T00:00:00+00:00",
                "created_at": "2026-12-14T00:00:00+00:00",
            }
        ],
    },
}


def test_cli_billing_plans_table_json_jsonl_and_filters(monkeypatch, capsys, console):  # noqa: F811
    seen: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append({"path": req.url.path, "params": dict(req.url.params)})
        rows = list(SAMPLE_PLANS)
        if req.url.params.get("kind"):
            rows = [r for r in rows if r["kind"] == req.url.params["kind"]]
        if req.url.params.get("interval"):
            rows = [r for r in rows if r["interval"] == req.url.params["interval"]]
        return httpx.Response(200, json=rows)

    _mock_http(monkeypatch, handler)

    # Table output
    assert cli.main(["billing", "plans"]) == 0
    out = _out(console)
    assert "Creator" in out
    assert "$29/mo" in out
    assert "BYOK" in out
    assert "unlimited" in out

    # --json single document + filters forwarded over HTTP
    capsys.readouterr()
    assert cli.main(["billing", "plans", "--kind", "topup", "--interval", "one_time", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload) == 1 and payload[0]["id"] == "topup_s"
    assert seen[-1] == {"path": "/v1/billing/plans", "params": {"kind": "topup", "interval": "one_time"}}

    # --format jsonl
    assert cli.main(["billing", "plans", "--format", "jsonl"]) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert [row["id"] for row in lines] == ["free", "creator", "topup_s", "self_hosted"]


def test_cli_billing_usage_table_json_and_error(monkeypatch, capsys, console):  # noqa: F811
    seen: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append({"path": req.url.path, "params": dict(req.url.params)})
        if req.url.params.get("month") == "bad":
            return httpx.Response(422, json={"detail": "month must look like 2026-12"})
        return httpx.Response(200, json=SAMPLE_USAGE)

    _mock_http(monkeypatch, handler)

    assert cli.main(["billing", "usage", "--month", "2026-12", "--ledger-limit", "5"]) == 0
    out = _out(console)
    assert "Acme Studio" in out
    assert "ord_abc" in out
    assert "5400" in out
    assert seen[-1] == {"path": "/v1/billing/usage", "params": {"ledger_limit": "5", "month": "2026-12"}}

    capsys.readouterr()
    assert cli.main(["billing", "usage", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["ai_credits"]["topup_credits_balance"] == 400

    # Non-zero exit + structured JSON error on API error
    capsys.readouterr()
    rc = cli.main(["billing", "usage", "--month", "bad", "--json"])
    assert rc == cli_output.EXIT_VALIDATION
    captured = capsys.readouterr()
    assert captured.out == ""
    err_lines = [json.loads(line) for line in captured.err.splitlines() if line.strip()]
    err_doc = next(d for d in reversed(err_lines) if "exitCode" in d)
    assert err_doc["status"] == 422
    assert err_doc["exitCode"] == cli_output.EXIT_VALIDATION


def test_cli_billing_topup_and_checkout_v2_non_interactive(monkeypatch, capsys, console):  # noqa: F811
    opened: list[str] = []
    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url) or True)

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content else {}
        seen.append((req.url.path, body))
        if req.url.path == "/v1/billing/topup":
            return httpx.Response(
                200,
                json={
                    "url": "https://sandbox.polar.sh/checkout/topup_1",
                    "checkout_id": "chk_topup_1",
                    "provider": "polar",
                    "pack": "topup_s",
                    "credits": 400,
                    "bonus_render_seconds": 1800,
                },
            )
        if req.url.path == "/v1/billing/checkout":
            return httpx.Response(
                200,
                json={"url": "https://sandbox.polar.sh/checkout/sub_1", "provider": "polar", "plan": body.get("plan")},
            )
        return httpx.Response(404, json={"detail": "missing"})

    _mock_http(monkeypatch, handler)

    # Top-up with --json never opens browser
    assert cli.main(["billing", "topup", "topup_s", "--open", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["pack"] == "topup_s"
    assert doc["url"] == "https://sandbox.polar.sh/checkout/topup_1"
    assert opened == []
    assert seen[-1] == ("/v1/billing/topup", {"pack": "topup_s"})

    # Top-up with --yes never prompts or opens browser
    assert cli.main(["billing", "topup", "--pack", "s", "--open", "--yes"]) == 0
    assert "https://sandbox.polar.sh/checkout/topup_1" in _out(console)
    assert opened == []

    # Missing pack returns usage exit code 2 (non-zero) with JSON error in --json mode
    capsys.readouterr()
    rc_missing = cli.main(["billing", "topup", "--json"])
    assert rc_missing == cli_output.EXIT_USAGE
    missing_err = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line.strip()]
    assert next(d for d in reversed(missing_err) if "exitCode" in d)["exitCode"] == cli_output.EXIT_USAGE

    # Checkout v2 supports creator + --interval year
    assert cli.main(["billing", "checkout", "creator", "--interval", "year", "--json"]) == 0
    chk_doc = json.loads(capsys.readouterr().out)
    assert chk_doc["url"] == "https://sandbox.polar.sh/checkout/sub_1"
    assert seen[-1] == ("/v1/billing/checkout", {"plan": "creator", "interval": "year"})


def test_cli_billing_whop_style_help(capsys, monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    with pytest.raises(SystemExit) as exc:
        cli.main(["billing", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "Usage: video-studio billing <command>" in out
    for sub in ("plans", "usage", "topup", "status", "checkout", "portal"):
        assert f"  {sub} " in out
