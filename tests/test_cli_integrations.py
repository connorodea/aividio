"""CLI tests for `video-studio integrations` (VS-09-003).

Verifies every subcommand (`connectors`, `export`, `validate`, `verify-webhook`, and
`subscriptions list|create|show|delete|deliveries|test`) against a mocked HTTP `Client`
(no DB shortcuts), `--json` single-document stdout purity, `--yes`/non-TTY non-prompting
behavior, semantic non-zero exit codes, and Whop-style `--help`.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from tests.test_cli_more import _out, console  # noqa: F401
from video_studio import cli, cli_output
from video_studio.client import Client, ClientConfig


def _mock_client(handler):
    cfg = ClientConfig("http://api.test", "vs_test_key")
    http = httpx.Client(base_url=cfg.url, transport=httpx.MockTransport(handler))
    return Client(cfg, http=http), http


def _sample_sub(sub_id: str = "sub_001", connector: str = "zapier") -> dict:
    return {
        "id": sub_id,
        "tenant_id": "00000000-0000-4000-8000-000000000001",
        "connector": connector,
        "target_url": "https://hooks.zapier.com/hooks/catch/1/2",
        "events": ["job.succeeded", "job.failed"],
        "active": True,
        "created_at": "2026-12-13T10:00:00+00:00",
    }


def _sample_delivery(sub_id: str = "sub_001") -> dict:
    return {
        "id": "dlv_001",
        "subscription_id": sub_id,
        "connector": "zapier",
        "delivery_id": "deliv-123",
        "event": "job.succeeded",
        "status": "delivered",
        "status_code": 200,
        "error": None,
        "target_url": "https://hooks.zapier.com/hooks/catch/1/2",
        "created_at": "2026-12-13T10:01:00+00:00",
    }


def test_integrations_cli_connectors_export_validate_and_verify(monkeypatch, capsys, console, tmp_path: Path):  # noqa: F811
    connectors_payload = {
        "base_url": "https://studio.example.com",
        "connectors": [
            {
                "name": "zapier",
                "display_name": "Zapier Platform App",
                "package_name": "video-studio",
                "license": "MIT",
                "pricing": "free",
                "auth": "bearer_api_key",
                "actions": ["create_job"],
                "triggers": ["job_finished"],
                "marketplace_published": False,
            },
            {
                "name": "make",
                "display_name": "Make Custom App",
                "package_name": "video-studio",
                "license": "MIT",
                "pricing": "free",
                "auth": "bearer_api_key",
                "actions": ["createJob", "getJob"],
                "triggers": ["jobFinished"],
                "marketplace_published": False,
            },
            {
                "name": "n8n",
                "display_name": "n8n Community Node",
                "package_name": "n8n-nodes-video-studio",
                "license": "MIT",
                "pricing": "free",
                "auth": "bearer_api_key",
                "actions": ["job:create", "job:get", "job:listFiles"],
                "triggers": ["videoStudioTrigger"],
                "marketplace_published": False,
            },
        ],
        "supported_events": ["job.succeeded", "job.failed", "job.canceled"],
        "signature_header": "X-VS-Signature",
        "delivery_header": "X-VS-Delivery",
        "event_header": "X-VS-Event",
        "valid": True,
        "template_count": 7,
        "voice_count": 6,
    }
    n8n_descriptor = {
        "connector": "n8n",
        "base_url": "https://studio.example.com",
        "valid": True,
        "descriptor": {
            "package.json": {"name": "n8n-nodes-video-studio", "license": "MIT"},
            "VideoStudio.node.json": {"name": "videoStudio"},
        },
    }
    make_descriptor = {
        "connector": "make",
        "base_url": "https://studio.example.com",
        "valid": True,
        "descriptor": {"name": "video-studio", "version": "1.0.0"},
    }
    validate_payload = {
        "valid": True,
        "base_url": "https://studio.example.com",
        "connectors": ["n8n", "make", "zapier"],
        "template_ids": ["bold"],
        "voice_ids": ["af_bella"],
        "events": ["job.succeeded", "job.failed", "job.canceled"],
    }
    verify_payload = {
        "valid": True,
        "timestamp": 1765645000,
        "delivery_id": "deliv-1",
        "event": "job.succeeded",
    }

    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path == "/v1/integrations/connectors":
            return httpx.Response(200, json=connectors_payload)
        if request.method == "GET" and request.url.path == "/v1/integrations/connectors/n8n":
            return httpx.Response(200, json=n8n_descriptor)
        if request.method == "GET" and request.url.path == "/v1/integrations/connectors/make":
            return httpx.Response(200, json=make_descriptor)
        if request.method == "POST" and request.url.path == "/v1/integrations/connectors/validate":
            return httpx.Response(200, json=validate_payload)
        if request.method == "POST" and request.url.path == "/v1/integrations/webhooks/verify":
            body = json.loads(request.content.decode("utf-8"))
            if body["signature"] == "bad-sig":
                return httpx.Response(401, json={"detail": "webhook signature mismatch"})
            return httpx.Response(200, json=verify_payload)
        return httpx.Response(404, json={"detail": "not found"})

    c, http = _mock_client(handler)
    with http:
        monkeypatch.setattr(cli, "_client", lambda: c)

        # connectors (human + --json)
        assert cli.main(["integrations", "connectors"]) == 0
        assert "n8n Community Node" in _out(console)
        capsys.readouterr()

        assert cli.main(["integrations", "connectors", "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == connectors_payload

        # export n8n to directory
        n8n_out = tmp_path / "n8n-out"
        assert cli.main(["integrations", "export", "n8n", "-o", str(n8n_out), "--json"]) == 0
        exported = json.loads(capsys.readouterr().out)
        assert exported["connector"] == "n8n"
        assert (n8n_out / "package.json").is_file()
        assert (n8n_out / "VideoStudio.node.json").is_file()

        # export make to file
        make_out = tmp_path / "make.json"
        assert (
            cli.main(
                [
                    "integrations",
                    "export",
                    "make",
                    "--base-url",
                    "https://studio.example.com",
                    "-o",
                    str(make_out),
                    "--json",
                ]
            )
            == 0
        )
        exported_make = json.loads(capsys.readouterr().out)
        assert exported_make["connector"] == "make"
        assert json.loads(make_out.read_text(encoding="utf-8")) == {"name": "video-studio", "version": "1.0.0"}

        # validate (human + --json)
        assert cli.main(["integrations", "validate"]) == 0
        assert "n8n, make, zapier" in _out(console)
        capsys.readouterr()

        assert cli.main(["integrations", "validate", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["valid"] is True

        # verify-webhook inline --body and --body-file
        raw = '{"id":"deliv-1","event":"job.succeeded","job":{"id":"j1"}}'
        assert cli.main(["integrations", "verify-webhook", "--signature", "t=1,v1=abc", "--body", raw, "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["valid"] is True

        body_file = tmp_path / "payload.json"
        body_file.write_text(raw, encoding="utf-8")
        assert (
            cli.main(
                ["integrations", "verify-webhook", "--signature", "t=1,v1=abc", "--body-file", str(body_file), "--json"]
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["event"] == "job.succeeded"

        # Negative: missing body/body-file -> non-zero; bad sig -> EXIT_AUTH (3)
        rc_missing = cli.main(["integrations", "verify-webhook", "--signature", "t=1,v1=abc", "--json"])
        assert rc_missing != 0
        capsys.readouterr()

        rc_bad_sig = cli.main(["integrations", "verify-webhook", "--signature", "bad-sig", "--body", raw, "--json"])
        assert rc_bad_sig == cli_output.EXIT_AUTH
        capsys.readouterr()

    assert ("GET", "/v1/integrations/connectors") in seen
    assert ("POST", "/v1/integrations/connectors/validate") in seen
    assert ("POST", "/v1/integrations/webhooks/verify") in seen


def test_integrations_cli_subscriptions_lifecycle_and_errors(monkeypatch, capsys, console):  # noqa: F811
    sub = _sample_sub("sub_xyz", "zapier")
    dlv = _sample_delivery("sub_xyz")
    created_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/v1/webhooks/subscriptions":
            return httpx.Response(200, json=[sub])
        if request.method == "POST" and request.url.path == "/v1/webhooks/subscriptions":
            body = json.loads(request.content.decode("utf-8"))
            created_bodies.append(body)
            if "127.0.0.1" in body.get("target_url", ""):
                return httpx.Response(422, json={"detail": "target_url must resolve exclusively to public addresses"})
            return httpx.Response(201, json=sub)
        if request.method == "GET" and request.url.path == "/v1/webhooks/subscriptions/sub_xyz":
            return httpx.Response(200, json=sub)
        if request.method == "GET" and request.url.path == "/v1/webhooks/subscriptions/sub_xyz/deliveries":
            return httpx.Response(200, json=[dlv])
        if request.method == "POST" and request.url.path == "/v1/webhooks/subscriptions/sub_xyz/test":
            return httpx.Response(200, json=dlv)
        if request.method == "DELETE" and request.url.path == "/v1/webhooks/subscriptions/sub_xyz":
            return httpx.Response(200, json={"id": "sub_xyz", "unsubscribed": True})
        return httpx.Response(404, json={"detail": "subscription not found"})

    c, http = _mock_client(handler)
    with http:
        monkeypatch.setattr(cli, "_client", lambda: c)

        # create
        assert (
            cli.main(
                [
                    "integrations",
                    "subscriptions",
                    "create",
                    "--connector",
                    "zapier",
                    "--target-url",
                    "https://hooks.zapier.com/hooks/catch/1/2",
                    "--event",
                    "job.succeeded",
                    "--event",
                    "job.failed",
                    "--json",
                ]
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out) == sub
        assert created_bodies[-1]["events"] == ["job.succeeded", "job.failed"]

        # list (human + --json)
        assert cli.main(["integrations", "subscriptions", "list", "--connector", "zapier"]) == 0
        assert "sub_xyz" in _out(console)
        capsys.readouterr()

        assert cli.main(["integrations", "subscriptions", "list", "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == [sub]

        # show
        assert cli.main(["integrations", "subscriptions", "show", "sub_xyz", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["id"] == "sub_xyz"

        # deliveries
        assert cli.main(["integrations", "subscriptions", "deliveries", "sub_xyz", "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == [dlv]

        # test (--yes never prompts)
        monkeypatch.setattr("builtins.input", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("prompted!")))
        assert cli.main(["integrations", "subscriptions", "test", "sub_xyz", "--yes", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["status"] == "delivered"

        # delete (--yes never prompts)
        assert cli.main(["integrations", "subscriptions", "delete", "sub_xyz", "--yes", "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == {"id": "sub_xyz", "unsubscribed": True}

        # Negative: 404 cross-tenant -> EXIT_NOT_FOUND (4)
        rc_404 = cli.main(["integrations", "subscriptions", "show", "sub_other_tenant", "--json"])
        assert rc_404 == cli_output.EXIT_NOT_FOUND
        capsys.readouterr()

        # Negative: 422 SSRF -> EXIT_VALIDATION (7)
        rc_422 = cli.main(
            [
                "integrations",
                "subscriptions",
                "create",
                "--connector",
                "n8n",
                "--target-url",
                "https://127.0.0.1/hook",
                "--json",
            ]
        )
        assert rc_422 == cli_output.EXIT_VALIDATION
        capsys.readouterr()


def test_integrations_cli_help_renders_whop_style(capsys):
    for argv in (
        ["integrations", "--help"],
        ["integrations", "subscriptions", "--help"],
        ["integrations", "export", "--help"],
    ):
        try:
            cli.main(argv)
        except SystemExit as exc:
            assert exc.code == 0
        out = capsys.readouterr().out
        assert "integrations" in out
        assert "Usage:" in out or "usage:" in out.lower()
