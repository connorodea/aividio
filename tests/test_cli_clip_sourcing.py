"""CLI tests for `video-studio clips search | fetch | list | takedown | policy | plan` (HTTP mocked)."""

from __future__ import annotations

import json

import httpx
import pytest

from video_studio import cli
from video_studio.client import Client, ClientConfig

CLIP_ID = "11111111-1111-4111-8111-111111111111"
PLAN_ID = "22222222-2222-4222-8222-222222222222"
TREND_ID = "33333333-3333-4333-8333-333333333333"
CONTENT_HASH = "a" * 64


def _install_mock_client(monkeypatch: pytest.MonkeyPatch, handler):
    calls: list[tuple[str, str, dict | None]] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else None
        calls.append((request.method, request.url.path, body))
        return handler(request)

    http = httpx.Client(transport=httpx.MockTransport(wrapped), base_url="http://testserver")
    c = Client(ClientConfig("http://testserver", "vs_test_key"), http=http)
    monkeypatch.setattr(cli, "_client", lambda: c)
    return calls


def test_clips_search_json_and_table(monkeypatch, capsys):
    calls = _install_mock_client(
        monkeypatch,
        lambda req: httpx.Response(
            200,
            json={
                "query": "mars rover",
                "sources_queried": ["public_domain", "wikimedia"],
                "total": 1,
                "candidates": [
                    {
                        "source_url": "https://images.nasa.gov/details/mars-1",
                        "platform": "nasa_gov",
                        "source_adapter": "public_domain",
                        "title": "Mars Rover Landing",
                        "channel_owner": "NASA",
                        "license_detected": "public_domain",
                        "use_mode": "licensed",
                        "total_score": 0.91,
                    }
                ],
                "warnings": [],
            },
        ),
    )
    rc = cli.main(["clips", "search", "mars rover", "--sources", "public_domain,wikimedia", "--cc-only", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["total"] == 1
    assert out["candidates"][0]["use_mode"] == "licensed"
    assert calls[-1][0] == "POST" and calls[-1][1] == "/v1/clips/sources/search"
    assert calls[-1][2]["cc_only"] is True

    # Human table mode
    assert cli.main(["clips", "search", "mars rover"]) == 0
    table_out = capsys.readouterr().out
    assert "NASA" in table_out and "Mars" in table_out


def test_clips_fetch_and_list_json(monkeypatch, capsys):
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/clips/sources/fetch":
            return httpx.Response(
                201,
                json={
                    "id": CLIP_ID,
                    "media_id": "44444444-4444-4444-8444-444444444444",
                    "source_url": "https://www.youtube.com/watch?v=demo1",
                    "platform": "youtube",
                    "channel_owner": "NewsDesk",
                    "title": "Breaking Clip",
                    "license_detected": "standard",
                    "use_mode": "fair_use_excerpt",
                    "duration_ms": 6000,
                    "taken_down": False,
                },
            )
        if req.url.path == "/v1/clips/sources":
            return httpx.Response(
                200,
                json={
                    "clips": [
                        {
                            "id": CLIP_ID,
                            "use_mode": "fair_use_excerpt",
                            "license_detected": "standard",
                            "duration_ms": 6000,
                            "platform": "youtube",
                            "channel_owner": "NewsDesk",
                            "taken_down": False,
                            "title": "Breaking Clip",
                        }
                    ],
                    "total": 1,
                },
            )
        return httpx.Response(404, json={"detail": "not found"})

    calls = _install_mock_client(monkeypatch, handler)
    rc = cli.main(
        [
            "clips",
            "fetch",
            "https://www.youtube.com/watch?v=demo1",
            "--in-s",
            "2",
            "--out-s",
            "8",
            "--channel",
            "NewsDesk",
            "--yes",
            "--json",
        ]
    )
    assert rc == 0
    fetched = json.loads(capsys.readouterr().out)
    assert fetched["id"] == CLIP_ID
    assert calls[-1][2]["segment_in_ms"] == 2000 and calls[-1][2]["segment_out_ms"] == 8000

    # Invalid window (out <= in) returns exit code 2 without HTTP call
    rc_bad = cli.main(["clips", "fetch", "https://example.com/v", "--in-s", "10", "--out-s", "5", "--json"])
    assert rc_bad == 2
    capsys.readouterr()

    assert cli.main(["clips", "list", "--use-mode", "fair_use_excerpt", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["total"] == 1 and listed["clips"][0]["id"] == CLIP_ID

    assert cli.main(["clips", "list"]) == 0
    list_out = capsys.readouterr().out
    assert "Sourced Clips (1)" in list_out and "News" in list_out


def test_clips_takedown_and_policy_commands(monkeypatch, capsys):
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/clips/sources/takedown":
            return httpx.Response(
                201,
                json={
                    "id": "55555555-5555-4555-8555-555555555555",
                    "reason": "Owner request",
                    "removed_clip_ids": [CLIP_ID],
                    "flagged_job_ids": [],
                    "flagged_publication_ids": [],
                },
            )
        if req.url.path == "/v1/clips/policy" and req.method == "GET":
            return httpx.Response(
                200,
                json={"policy": {"max_excerpt_seconds": 10.0, "max_unlicensed_ratio": 0.30}, "recent_audits": []},
            )
        if req.url.path == "/v1/clips/policy" and req.method == "PUT":
            return httpx.Response(
                200,
                json={
                    "policy": {"max_excerpt_seconds": 8.0, "max_unlicensed_ratio": 0.25},
                    "audit": {"id": "a1", "reason": "Stricter editorial standard"},
                },
            )
        if req.url.path == "/v1/clips/policy/audit":
            return httpx.Response(200, json={"audits": [{"id": "a1"}], "total": 1})
        return httpx.Response(404, json={"detail": "not found"})

    _install_mock_client(monkeypatch, handler)

    # Takedown missing target -> usage error
    assert cli.main(["clips", "takedown", "--reason", "DMCA", "--json"]) == 2
    capsys.readouterr()

    assert cli.main(["clips", "takedown", "--clip-id", CLIP_ID, "--reason", "Owner request", "--yes", "--json"]) == 0
    td = json.loads(capsys.readouterr().out)
    assert td["removed_clip_ids"] == [CLIP_ID]

    # Bare `clips policy --json` shows policy
    assert cli.main(["clips", "policy", "--json"]) == 0
    pol = json.loads(capsys.readouterr().out)
    assert pol["policy"]["max_excerpt_seconds"] == 10.0

    # `clips policy set` updates with audit reason
    assert (
        cli.main(
            [
                "clips",
                "policy",
                "set",
                "--max-excerpt-seconds",
                "8",
                "--max-unlicensed-ratio",
                "0.25",
                "--reason",
                "Stricter editorial standard",
                "--yes",
                "--json",
            ]
        )
        == 0
    )
    updated = json.loads(capsys.readouterr().out)
    assert updated["policy"]["max_excerpt_seconds"] == 8.0

    # `clips policy set` with no flags -> usage error
    assert cli.main(["clips", "policy", "set", "--json"]) == 2
    capsys.readouterr()

    # `clips policy audit`
    assert cli.main(["clips", "policy", "audit", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["total"] == 1


def test_clips_plan_create_realtime_list_approve_and_errors(monkeypatch, capsys):
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/clips/plans" and req.method == "POST":
            return httpx.Response(
                201,
                json={"id": PLAN_ID, "status": "awaiting_approval", "content_hash": CONTENT_HASH, "mode": "standard"},
            )
        if req.url.path == "/v1/clips/plans/realtime":
            return httpx.Response(
                201,
                json={
                    "id": PLAN_ID,
                    "status": "awaiting_approval",
                    "content_hash": CONTENT_HASH,
                    "mode": "realtime",
                    "trend_report_id": TREND_ID,
                },
            )
        if req.url.path == "/v1/clips/plans" and req.method == "GET":
            return httpx.Response(200, json={"plans": [{"id": PLAN_ID}], "total": 1})
        if req.url.path == f"/v1/clips/plans/{PLAN_ID}/approve":
            return httpx.Response(200, json={"id": PLAN_ID, "status": "approved", "content_hash": CONTENT_HASH})
        return httpx.Response(403, json={"detail": "source blocked"})

    _install_mock_client(monkeypatch, handler)

    assert cli.main(["clips", "plan", "create", "AI Summit", "--brief", "Analyze announcements", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "awaiting_approval"

    assert cli.main(["clips", "plan", "create", "--trend-report-id", TREND_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "realtime"

    assert cli.main(["clips", "plan", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["total"] == 1

    assert (
        cli.main(["clips", "plan", "approve", PLAN_ID, "--hash", CONTENT_HASH, "--queue-render", "--yes", "--json"])
        == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "approved"

    # Non-zero exit code on HTTP 403 error
    rc_err = cli.main(["clips", "fetch", "https://blocked.example.com/v", "--json"])
    assert rc_err != 0
    capsys.readouterr()


def test_existing_clips_srt_and_suggest_remain_intact(monkeypatch, tmp_path, capsys):
    srt = tmp_path / "talk.srt"
    srt.write_text(
        "1\n00:00:00,000 --> 00:00:22,000\nWhy do ocean tides rise twice every single day?\n",
        encoding="utf-8",
    )
    # Local SRT mode still works
    assert cli.main(["clips", str(srt), "--min", "15", "--max", "60", "--json"]) == 0
    local_out = json.loads(capsys.readouterr().out)
    assert isinstance(local_out, list)

    # HTTP `clips suggest` still works
    _install_mock_client(
        monkeypatch,
        lambda req: httpx.Response(
            200, json={"clips": [{"start_ms": 0, "end_ms": 22000, "score": 0.9, "title": "Ocean Tides"}]}
        ),
    )
    assert cli.main(["clips", "suggest", str(srt), "--json"]) == 0
    suggest_out = json.loads(capsys.readouterr().out)
    assert suggest_out["clips"][0]["title"] == "Ocean Tides"
