"""Regression assertions for CLI exit codes, including the 4 refactored exit-code paths in `cli.py`
(`_login`, `_voices`, `main()` KeyboardInterrupt, and `main()` exception dispatch)."""

from __future__ import annotations

import json

import httpx
import pytest

from video_studio import cli, cli_output
from video_studio.client import Client, ClientConfig, ClientError
from video_studio.fish_agent import FishAgentError
from video_studio.youtube import PublishError


def _mock_client(monkeypatch, handler):
    def _factory():
        ctx = cli_output.current_context()
        cfg = ClientConfig("https://api.example", "vs_test")
        http = httpx.Client(
            base_url=cfg.url,
            headers={"Authorization": f"Bearer {cfg.api_key}"},
            transport=httpx.MockTransport(handler),
        )
        return Client(cfg, http=http, idempotency_key=ctx.idempotency_key)

    monkeypatch.setattr(cli, "_client", _factory)


def _parse_cli_error_json(stderr: str) -> dict:
    """Extract the single CLI JSON error payload from stderr, tolerating structured httpx log lines."""
    errors: list[dict] = []
    for raw_line in stderr.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        doc = json.loads(line)
        if isinstance(doc, dict) and "logger" in doc and "level" in doc and "exitCode" not in doc:
            continue
        errors.append(doc)
    assert len(errors) == 1, f"expected exactly 1 CLI JSON error payload on stderr, got {errors!r} (raw={stderr!r})"
    return errors[0]


def test_voices_empty_returns_exit_ok_in_human_and_json_modes(monkeypatch, capsys):
    _mock_client(monkeypatch, lambda _req: httpx.Response(200, json=[]))

    assert cli.main(["voices"]) == cli_output.EXIT_OK
    capsys.readouterr()

    assert cli.main(["--json", "voices"]) == cli_output.EXIT_OK
    assert json.loads(capsys.readouterr().out) == []


@pytest.mark.parametrize(
    ("exc", "expected_rc"),
    [
        (ClientError("unauthorized", status=401), cli_output.EXIT_AUTH),
        (ClientError("forbidden", status=403), cli_output.EXIT_AUTH),
        (ClientError("server boom", status=503), cli_output.EXIT_SERVER),
        (TimeoutError("timed out"), cli_output.EXIT_TIMEOUT),
        (httpx.ConnectError("connection refused"), cli_output.EXIT_SERVER),
        (OSError("socket failure"), cli_output.EXIT_ERROR),
    ],
)
def test_login_failure_returns_consistent_semantic_exit_codes(monkeypatch, capsys, exc, expected_rc):
    class _FailingClient:
        def __init__(self, *_args, **_kwargs):
            pass

        def health(self):
            raise exc

        def jobs(self, **_kwargs):
            return []

    monkeypatch.setattr("video_studio.client.Client", _FailingClient)

    rc_human = cli.main(["login", "--url", "https://api.example", "--key", "vs_bad", "--no-input"])
    assert rc_human == expected_rc
    capsys.readouterr()

    rc_json = cli.main(["--json", "--no-input", "login", "--url", "https://api.example", "--key", "vs_bad"])
    assert rc_json == expected_rc
    captured = capsys.readouterr()
    assert captured.out == ""
    err = _parse_cli_error_json(captured.err)
    assert err["exitCode"] == expected_rc


def test_main_keyboard_interrupt_returns_130(monkeypatch):
    def _boom(_req: httpx.Request) -> httpx.Response:
        raise KeyboardInterrupt

    _mock_client(monkeypatch, _boom)
    assert cli.main(["jobs"]) == cli_output.EXIT_INTERRUPTED == 130


@pytest.mark.parametrize(
    ("status", "expected_rc"),
    [
        (400, cli_output.EXIT_ERROR),
        (401, cli_output.EXIT_AUTH),
        (403, cli_output.EXIT_AUTH),
        (404, cli_output.EXIT_NOT_FOUND),
        (408, cli_output.EXIT_TIMEOUT),
        (409, cli_output.EXIT_CONFLICT),
        (422, cli_output.EXIT_VALIDATION),
        (429, cli_output.EXIT_RATE_LIMITED),
        (500, cli_output.EXIT_SERVER),
        (503, cli_output.EXIT_SERVER),
    ],
)
def test_main_http_error_dispatch_returns_semantic_exit_codes(monkeypatch, capsys, status, expected_rc):
    _mock_client(
        monkeypatch,
        lambda _req: httpx.Response(status, json={"detail": f"err {status}"}, headers={"X-Request-Id": "req-1"}),
    )

    assert cli.main(["jobs"]) == expected_rc
    capsys.readouterr()

    assert cli.main(["--json", "jobs"]) == expected_rc
    captured = capsys.readouterr()
    assert captured.out == ""
    err = _parse_cli_error_json(captured.err)
    assert err["exitCode"] == expected_rc
    assert err["status"] == status


@pytest.mark.parametrize(
    ("exc", "expected_rc"),
    [
        (PublishError("generic publish error"), cli_output.EXIT_ERROR),
        (PublishError("bad auth", kind="auth"), cli_output.EXIT_AUTH),
        (PublishError("quota hit", kind="quota"), cli_output.EXIT_RATE_LIMITED),
        (FishAgentError("fish failed"), cli_output.EXIT_ERROR),
        (httpx.ConnectError("offline"), cli_output.EXIT_SERVER),
        (TimeoutError("deadline exceeded"), cli_output.EXIT_TIMEOUT),
        (cli_output.NoInputError("prompt disabled"), cli_output.EXIT_USAGE),
    ],
)
def test_main_non_http_exception_dispatch_exit_codes(monkeypatch, capsys, exc, expected_rc):
    def _boom(_req: httpx.Request) -> httpx.Response:
        raise exc

    _mock_client(monkeypatch, _boom)

    assert cli.main(["jobs"]) == expected_rc
    capsys.readouterr()

    assert cli.main(["--json", "jobs"]) == expected_rc
    captured = capsys.readouterr()
    assert captured.out == ""
    err = _parse_cli_error_json(captured.err)
    assert err["exitCode"] == expected_rc
