"""Cross-lane integration tests for Wave 1 CLI merge:
verifies that global flags from cli-agent-flags (--json, --no-input, --url, --api-key, --idempotency-key),
structured stderr error envelopes, semantic exit codes, and shell completion work seamlessly across
cli-studio-group, cli-agent-suite, cli-core-parity, and cli-creative-descript.
"""

from __future__ import annotations

import json

import httpx
import pytest

from video_studio import cli, cli_output
from video_studio.client import Client, ClientConfig


def _install_http(monkeypatch, handler):
    seen: list[httpx.Request] = []

    def _wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    def _make_client():
        ctx = cli_output.current_context()
        cfg = ClientConfig.load(url=ctx.url, api_key=ctx.api_key)
        http = httpx.Client(
            base_url=cfg.url,
            headers={"Authorization": f"Bearer {cfg.api_key}"},
            transport=httpx.MockTransport(_wrapped),
        )
        return Client(cfg, http=http, idempotency_key=ctx.idempotency_key)

    monkeypatch.setattr(cli, "_client", _make_client)
    return seen


def _last_json_error(stderr: str) -> dict:
    objs = [json.loads(line) for line in stderr.splitlines() if line.strip()]
    return next(obj["error"] for obj in reversed(objs) if "error" in obj)


@pytest.mark.parametrize(
    ("argv", "method", "path", "response_body"),
    [
        (
            ["--json", "studio", "capabilities"],
            "GET",
            "/v1/studio/capabilities",
            {"transcription": {"available": True}},
        ),
        (
            ["--json", "agent", "status"],
            "GET",
            "/v1/agent/status",
            {"available": True, "reason": None, "model": "haiku", "tenant_month_usd": 0.0},
        ),
        (["--json", "presets", "list"], "GET", "/v1/presets", []),
        (
            ["--json", "publish-adapter", "status"],
            "GET",
            "/v1/descript/status",
            {"drive_id": "d1", "drive_name": "Acme", "adapter_version": "1"},
        ),
        (["--json", "uploads", "show", "u1"], "GET", "/v1/uploads/u1", {"id": "u1", "status": "ready"}),
        (["--json", "creative", "remote", "elements"], "GET", "/v1/creative/elements", {"items": [], "total": 0}),
    ],
)
def test_global_json_flag_before_subcommand_works_across_all_lanes(
    monkeypatch, capsys, argv, method, path, response_body
):
    monkeypatch.setenv("VS_API_URL", "https://api.example")
    monkeypatch.setenv("VS_API_KEY", "vs_k")
    seen = _install_http(monkeypatch, lambda req: httpx.Response(200, json=response_body))
    assert cli.main(argv) == cli_output.EXIT_OK
    out = capsys.readouterr().out
    assert json.loads(out) == response_body
    assert len(seen) == 1
    assert seen[0].method == method
    assert seen[0].url.path == path


def test_global_json_before_make_dry_run_emits_estimate_json(monkeypatch, capsys):
    monkeypatch.setenv("VS_API_URL", "https://api.example")
    monkeypatch.setenv("VS_API_KEY", "vs_k")
    estimate = {
        "resolved": {"template": "bold", "visuals": "stock"},
        "duration": {"expected_seconds": 20.0, "scenes": 4},
        "quota": {"allowed": True, "plan": "free", "render_seconds_used": 0, "render_seconds_remaining": 300},
        "cost": {"estimated_usd": 0.0, "max_usd": 0.0, "reason": None, "breakdown": {}},
    }
    seen = _install_http(monkeypatch, lambda req: httpx.Response(200, json=estimate))
    assert cli.main(["--json", "make", "How tides work", "--dry-run"]) == cli_output.EXIT_OK
    assert json.loads(capsys.readouterr().out) == estimate
    assert seen[0].url.path == "/v1/jobs/estimate"


def test_global_json_before_ask_once_emits_single_json_doc(monkeypatch, capsys):
    monkeypatch.setenv("VS_API_URL", "https://api.example")
    monkeypatch.setenv("VS_API_KEY", "vs_k")

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/agent/status":
            return httpx.Response(200, json={"available": True, "reason": None, "model": "haiku"})
        if req.url.path == "/v1/agent/conversations" and req.method == "POST":
            return httpx.Response(201, json={"id": "c1", "title": "hi"})
        if req.url.path == "/v1/agent/conversations/c1/messages":
            return httpx.Response(202, json={"run": {"id": "r1", "status": "running"}, "reply": None})
        if req.url.path == "/v1/agent/conversations/c1/events":
            return httpx.Response(
                200,
                json=[
                    {"seq": 1, "run_id": "r1", "kind": "assistant_text", "data": {"text": "Hello!"}},
                    {
                        "seq": 2,
                        "run_id": "r1",
                        "kind": "run_finished",
                        "data": {"status": "succeeded", "stop_reason": "end_turn", "reply": "Hello!"},
                    },
                ],
            )
        if req.url.path == "/v1/agent/conversations/c1/trace":
            return httpx.Response(200, json=[])
        raise AssertionError(f"unexpected {req.method} {req.url}")

    _install_http(monkeypatch, handler)
    assert cli.main(["--json", "ask", "--once", "hi"]) == cli_output.EXIT_OK
    data = json.loads(capsys.readouterr().out)
    assert data["conversation_id"] == "c1"
    assert data["run_id"] == "r1"
    assert data["status"] == "succeeded"
    assert data["reply"] == "Hello!"


@pytest.mark.parametrize(
    "argv",
    [
        ["--no-input", "--json", "studio", "projects", "delete", "p1"],
        ["--no-input", "--json", "agent", "memory", "delete", "n1"],
        ["--no-input", "--json", "agent", "schedules", "delete", "s1"],
        ["--no-input", "--json", "presets", "delete", "pr1"],
        ["--no-input", "--json", "voicebox", "delete"],
        ["--no-input", "--json", "uploads", "delete", "u1"],
    ],
)
def test_global_no_input_refuses_destructive_deletes_without_yes(monkeypatch, capsys, argv):
    monkeypatch.setenv("VS_API_URL", "https://api.example")
    monkeypatch.setenv("VS_API_KEY", "vs_k")
    seen = _install_http(monkeypatch, lambda req: pytest.fail(f"must not call HTTP: {req.method} {req.url}"))
    rc = cli.main(argv)
    assert rc == cli_output.EXIT_USAGE
    captured = capsys.readouterr()
    assert captured.out == ""
    err = _last_json_error(captured.err)
    assert err["code"] == "no_input"
    assert seen == []


def test_global_url_does_not_collide_with_publish_adapter_import_media_url(monkeypatch, capsys):
    monkeypatch.setenv("VS_API_KEY", "vs_k")

    def handler(req: httpx.Request) -> httpx.Response:
        assert str(req.url) == "https://custom.api.example/v1/descript/jobs/import/project_media"
        body = json.loads(req.content)
        assert body["add_media"] == {"intro.mp4": {"url": "https://cdn.example/intro.mp4"}}
        return httpx.Response(201, json={"job_id": "j1", "project_id": "p1"})

    seen = _install_http(monkeypatch, handler)
    rc = cli.main(
        [
            "--url",
            "https://custom.api.example",
            "--json",
            "publish-adapter",
            "import",
            "project",
            "--project-name",
            "Demo",
            "--url",
            "intro.mp4=https://cdn.example/intro.mp4",
        ]
    )
    assert rc == cli_output.EXIT_OK
    assert json.loads(capsys.readouterr().out)["job_id"] == "j1"
    assert len(seen) == 1


@pytest.mark.parametrize(
    ("argv", "status", "expected_rc"),
    [
        (["--json", "studio", "projects", "show", "p1"], 404, cli_output.EXIT_NOT_FOUND),
        (["--json", "agent", "status"], 401, cli_output.EXIT_AUTH),
        (["--json", "agent", "costs"], 429, cli_output.EXIT_RATE_LIMITED),
        (["--json", "presets", "show", "p1"], 503, cli_output.EXIT_SERVER),
        (["--json", "publish-adapter", "jobs", "show", "j1"], 409, cli_output.EXIT_CONFLICT),
    ],
)
def test_semantic_exit_codes_and_request_id_across_all_lanes(monkeypatch, capsys, argv, status, expected_rc):
    monkeypatch.setenv("VS_API_URL", "https://api.example")
    monkeypatch.setenv("VS_API_KEY", "vs_k")
    _install_http(
        monkeypatch,
        lambda req: httpx.Response(
            status,
            json={"detail": f"boom {status}"},
            headers={"X-Request-Id": f"req-{status}"},
        ),
    )
    rc = cli.main(argv)
    assert rc == expected_rc
    captured = capsys.readouterr()
    assert captured.out == ""
    err = _last_json_error(captured.err)
    assert err["status"] == status
    assert err["request_id"] == f"req-{status}"


def test_completion_includes_all_wave1_command_groups(capsys):
    for shell in ("bash", "zsh", "fish"):
        assert cli.main(["completion", shell]) == cli_output.EXIT_OK
        out = capsys.readouterr().out
        for group in (
            "studio",
            "agent",
            "publish-adapter",
            "presets",
            "scripts",
            "voicebox",
            "billing",
            "estimate",
            "version",
        ):
            assert group in out, f"{group!r} missing from {shell} completion"
