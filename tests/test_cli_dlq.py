"""Tests for `video-studio dlq list | show | inspect | requeue` over mocked HTTP."""

from __future__ import annotations

import json
import sys

import httpx
from rich.console import Console

from video_studio import cli
from video_studio.client import Client, ClientConfig

JOB_ID = "11111111-2222-4333-8444-555555555555"

QUARANTINED_JOB = {
    "id": JOB_ID,
    "topic": "Poison pill render",
    "template": "bold",
    "kind": "video",
    "status": "failed",
    "stage": "render",
    "progress": 0.4,
    "detail": "attempt limit reached",
    "attempts": 4,
    "error": "the worker stopped while running this job several times; it was not retried again",
    "result": None,
    "created_at": "2026-12-12T10:00:00Z",
    "started_at": "2026-12-12T10:00:05Z",
    "finished_at": "2026-12-12T10:05:00Z",
    "quarantined": True,
    "quarantine": {
        "quarantined": True,
        "reason": "worker_lost",
        "error": "the worker stopped while running this job several times; it was not retried again",
        "attempts": 4,
        "quarantined_at": "2026-12-12T10:05:00Z",
        "requeued_count": 0,
    },
}

REQUEUED_JOB = {
    **QUARANTINED_JOB,
    "status": "queued",
    "stage": None,
    "progress": 0.0,
    "detail": "requeued from dead-letter quarantine",
    "attempts": 0,
    "error": None,
    "started_at": None,
    "finished_at": None,
    "quarantined": False,
    "quarantine": {
        **QUARANTINED_JOB["quarantine"],
        "quarantined": False,
        "requeued_count": 1,
        "last_requeued_at": "2026-12-12T10:10:00Z",
        "requeue_reason": "fixed worker memory",
    },
}


def _install_http_client(monkeypatch, handler):
    requests: list[tuple[str, str, bytes]] = []

    def _dispatch(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, str(request.url), request.content))
        return handler(request)

    http = httpx.Client(
        base_url="http://testserver",
        headers={"Authorization": "Bearer vs_test"},
        transport=httpx.MockTransport(_dispatch),
    )
    client = Client(ClientConfig("http://testserver", "vs_test"), http=http)
    console = Console(width=120, color_system=None, force_terminal=False)
    monkeypatch.setattr(cli, "_client", lambda: client)
    monkeypatch.setattr(cli, "_console", lambda: console)
    return requests


def test_dlq_list_human_and_json_and_params(monkeypatch, capsys):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/v1/jobs/dead-letter"
        return httpx.Response(200, json=[QUARANTINED_JOB])

    reqs = _install_http_client(monkeypatch, handler)

    assert cli.main(["dlq", "list", "--limit", "5", "--before", "2026-12-12T12:00:00Z"]) == 0
    out = capsys.readouterr().out
    assert "Dead-Letter Queue (1)" in out
    assert JOB_ID[:8] in out
    assert "worker_lost" in out
    assert "limit=5" in reqs[0][1]
    assert "before=2026-12-12T12%3A00%3A00Z" in reqs[0][1]

    assert cli.main(["dlq", "list", "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == [QUARANTINED_JOB]
    assert len(captured.out.strip().splitlines()) == 1


def test_dlq_list_empty_and_error(monkeypatch, capsys):
    _install_http_client(monkeypatch, lambda _r: httpx.Response(200, json=[]))
    assert cli.main(["dlq", "list"]) == 0
    assert "No quarantined jobs" in capsys.readouterr().out

    from video_studio import cli_output

    _install_http_client(monkeypatch, lambda _r: httpx.Response(503, json={"detail": "database unavailable"}))
    assert cli.main(["dlq", "list", "--json"]) == cli_output.EXIT_SERVER
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "503" in captured.err


def test_dlq_show_and_inspect_alias(monkeypatch, capsys):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == f"/v1/jobs/dead-letter/{JOB_ID}"
        return httpx.Response(200, json=QUARANTINED_JOB)

    _install_http_client(monkeypatch, handler)

    assert cli.main(["dlq", "show", JOB_ID]) == 0
    out = capsys.readouterr().out
    assert JOB_ID in out
    assert "worker_lost" in out

    assert cli.main(["dlq", "inspect", JOB_ID, "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == QUARANTINED_JOB
    assert len(captured.out.strip().splitlines()) == 1


def test_dlq_show_404_returns_nonzero(monkeypatch, capsys):
    from video_studio import cli_output

    _install_http_client(monkeypatch, lambda _r: httpx.Response(404, json={"detail": "quarantined job not found"}))
    assert cli.main(["dlq", "show", JOB_ID, "--json"]) == cli_output.EXIT_NOT_FOUND
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "404" in captured.err


def test_dlq_requeue_non_tty_yes_reason_and_json(monkeypatch, capsys):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == f"/v1/jobs/{JOB_ID}/requeue"
        return httpx.Response(202, json=REQUEUED_JOB)

    reqs = _install_http_client(monkeypatch, handler)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)

    # Non-TTY never prompts even without --yes.
    assert cli.main(["dlq", "requeue", JOB_ID, "--reason", "fixed worker memory"]) == 0
    out = capsys.readouterr().out
    assert "requeued" in out and JOB_ID in out
    assert json.loads(reqs[0][2]) == {"reason": "fixed worker memory"}

    # --yes + --json prints one clean JSON document on stdout.
    assert cli.main(["dlq", "requeue", JOB_ID, "--yes", "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == REQUEUED_JOB
    assert len(captured.out.strip().splitlines()) == 1
    assert json.loads(reqs[1][2]) == {}


def test_dlq_requeue_interactive_prompt_confirm_and_abort(monkeypatch, capsys):
    _install_http_client(monkeypatch, lambda _r: httpx.Response(202, json=REQUEUED_JOB))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)

    monkeypatch.setattr("builtins.input", lambda _prompt: "n")
    assert cli.main(["dlq", "requeue", JOB_ID]) == 1
    assert "aborted" in capsys.readouterr().err

    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    assert cli.main(["dlq", "requeue", JOB_ID]) == 0
    assert "requeued" in capsys.readouterr().out


def test_dlq_requeue_conflict_returns_nonzero(monkeypatch, capsys):
    from video_studio import cli_output

    _install_http_client(
        monkeypatch, lambda _r: httpx.Response(409, json={"detail": "job is not in dead-letter quarantine"})
    )
    assert cli.main(["dlq", "requeue", JOB_ID, "--yes", "--json"]) == cli_output.EXIT_CONFLICT
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "409" in captured.err
