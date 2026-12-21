"""Tests for `video-studio scorecard show | run | verdict` over mocked HTTP (VS-15-007)."""

from __future__ import annotations

import json

import httpx
from rich.console import Console

from video_studio import cli, cli_output
from video_studio.client import Client, ClientConfig

JOB_ID = "11111111-2222-4333-8444-555555555555"
SHA = "a" * 64

PASSING = {
    "schema": 1,
    "job_id": JOB_ID,
    "status": "pass",
    "output_sha256": SHA,
    "reference": {"profile_id": "bold", "width": 1080, "height": 1920},
    "measured": {"width": 1080, "height": 1920, "cuts_per_min": 24.0, "wpm": 162.0},
    "pacing": [
        {"name": "pace_median_shot", "passed": True, "measured": 2.0, "band": [1.97, 2.03], "reference": 2.0},
        {"name": "chapters", "passed": None, "measured": 0, "band": None, "reference": None},
    ],
    "rubric": {"applicable": False},
    "claims": {"applicable": False},
    "final_qa": {"applicable": False},
    "numeric": {"passed": True, "checks": [{"name": "captions", "passed": True, "detail": "5 captions"}]},
    "technical": {"passed": True, "problems": []},
    "defects": [],
    "human_verdict": {"verdict": "pending", "note": "", "at": None},
    "publish_gate": {"open": True, "reason": None},
}

NEEDS_REVIEW = {
    **PASSING,
    "status": "needs_review",
    "defects": ["pace cuts_per_min: measured 0.0, band [10.0, 30.0]"],
    "publish_gate": {"open": False, "reason": "needs_review: this video is below the quality bar"},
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
    console = Console(width=140, color_system=None, force_terminal=False)
    monkeypatch.setattr(cli, "_client", lambda: client)
    monkeypatch.setattr(cli, "_console", lambda: console)
    return requests


def test_show_human_and_json(monkeypatch, capsys):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == f"/v1/jobs/{JOB_ID}/scorecard"
        return httpx.Response(200, json=PASSING)

    _install_http_client(monkeypatch, handler)

    assert cli.main(["scorecard", "show", JOB_ID]) == 0
    out = capsys.readouterr().out
    assert "PASS" in out
    assert "pace_median_shot" in out
    assert "publish gate: open" in out
    assert "not applicable" in out

    assert cli.main(["scorecard", "show", JOB_ID, "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == PASSING
    assert len(captured.out.strip().splitlines()) == 1


def test_show_lists_defects_and_a_closed_gate(monkeypatch, capsys):
    _install_http_client(monkeypatch, lambda _r: httpx.Response(200, json=NEEDS_REVIEW))

    assert cli.main(["scorecard", "show", JOB_ID]) == 0
    out = capsys.readouterr().out
    assert "NEEDS_REVIEW" in out
    assert "publish gate: closed" in out
    assert "defect: pace cuts_per_min" in out


def test_show_without_a_scorecard_is_not_found(monkeypatch, capsys):
    _install_http_client(monkeypatch, lambda _r: httpx.Response(404, json={"detail": "no scorecard"}))
    assert cli.main(["scorecard", "show", JOB_ID, "--json"]) == cli_output.EXIT_NOT_FOUND
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "404" in captured.err


def test_run_posts_the_reference_and_exits_zero_on_review(monkeypatch, capsys):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == f"/v1/jobs/{JOB_ID}/scorecard"
        return httpx.Response(200, json=NEEDS_REVIEW)

    reqs = _install_http_client(monkeypatch, handler)

    assert cli.main(["scorecard", "run", JOB_ID, "--reference", "bold", "--json"]) == 0
    assert json.loads(reqs[0][2]) == {"reference_profile_id": "bold"}
    captured = capsys.readouterr()
    assert json.loads(captured.out)["status"] == "needs_review"
    assert len(captured.out.strip().splitlines()) == 1


def test_run_without_reference_uses_the_job_template(monkeypatch, capsys):
    reqs = _install_http_client(monkeypatch, lambda _r: httpx.Response(200, json=PASSING))

    assert cli.main(["scorecard", "run", JOB_ID]) == 0
    assert json.loads(reqs[0][2]) == {}
    assert "PASS" in capsys.readouterr().out


def test_run_strict_fails_when_the_video_needs_review(monkeypatch, capsys):
    _install_http_client(monkeypatch, lambda _r: httpx.Response(200, json=NEEDS_REVIEW))
    assert cli.main(["scorecard", "run", JOB_ID, "--strict", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "needs_review"

    _install_http_client(monkeypatch, lambda _r: httpx.Response(200, json=PASSING))
    assert cli.main(["scorecard", "run", JOB_ID, "--strict", "--json"]) == 0


def test_run_on_an_unfinished_job_is_a_conflict(monkeypatch, capsys):
    _install_http_client(
        monkeypatch, lambda _r: httpx.Response(409, json={"detail": "only a succeeded job can be scored"})
    )
    assert cli.main(["scorecard", "run", JOB_ID, "--json"]) == cli_output.EXIT_CONFLICT
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "409" in captured.err


def test_verdict_reject_with_yes_sends_the_note(monkeypatch, capsys):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == f"/v1/jobs/{JOB_ID}/scorecard/verdict"
        return httpx.Response(200, json={**PASSING, "human_verdict": {"verdict": "rejected", "note": "off-brand"}})

    reqs = _install_http_client(monkeypatch, handler)

    assert cli.main(["scorecard", "verdict", JOB_ID, "reject", "--note", "off-brand", "--yes", "--json"]) == 0
    assert json.loads(reqs[0][2]) == {"verdict": "rejected", "note": "off-brand"}
    captured = capsys.readouterr()
    assert json.loads(captured.out)["human_verdict"]["verdict"] == "rejected"
    assert len(captured.out.strip().splitlines()) == 1


def test_verdict_accept_maps_to_accepted_and_does_not_prompt_without_a_tty(monkeypatch, capsys):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/v1/jobs/{JOB_ID}/scorecard/verdict"
        return httpx.Response(200, json=PASSING)

    reqs = _install_http_client(monkeypatch, handler)
    monkeypatch.setattr("builtins.input", lambda *_a: (_ for _ in ()).throw(AssertionError("must not prompt")))

    assert cli.main(["scorecard", "verdict", JOB_ID, "accept"]) == 0
    assert json.loads(reqs[0][2]) == {"verdict": "accepted", "note": ""}
    assert "recorded accepted" in capsys.readouterr().out


def test_verdict_without_a_scorecard_is_a_conflict(monkeypatch, capsys):
    _install_http_client(monkeypatch, lambda _r: httpx.Response(409, json={"detail": "no scorecard yet"}))
    assert cli.main(["scorecard", "verdict", JOB_ID, "reject", "--yes", "--json"]) == cli_output.EXIT_CONFLICT
    assert capsys.readouterr().out == ""


def test_verdict_rejects_unknown_values_at_parse_time(capsys):
    try:
        cli.main(["scorecard", "verdict", JOB_ID, "maybe", "--yes"])
    except SystemExit as exc:
        assert exc.code != 0
    else:
        raise AssertionError("an unknown verdict must not be sent")
