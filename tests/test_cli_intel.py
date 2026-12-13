"""CLI tests for `video-studio intel` (VS-09-008): HTTP mocked via httpx.MockTransport, no local DB shortcuts."""

from __future__ import annotations

import io
import json
import uuid
from pathlib import Path

import httpx
import pytest
from rich.console import Console

from video_studio import cli, cli_output
from video_studio.client import Client, ClientConfig

REPORT_ID = str(uuid.uuid4())
CHANNEL_ID = str(uuid.uuid4())

TREND_REPORT = {
    "id": REPORT_ID,
    "created_at": "2026-06-02T12:00:00Z",
    "generated_at": "2026-06-02T12:00:00Z",
    "source_provider": "youtube_data_api_v3",
    "source_license": "official_api",
    "queries": ["workshop"],
    "channel_id": None,
    "suggestions": [
        {
            "topic": "French Cleat Tool Wall",
            "angle": "Short-form breakout (8.0x channel median views)",
            "score": 100.0,
            "source": {
                "provider": "youtube_data_api_v3",
                "license_type": "official_api",
                "query": "workshop",
                "video_id": "sample-0000",
                "video_url": "https://www.youtube.com/watch?v=sample-0000",
                "title": "French Cleat Tool Wall",
                "channel_id": "ch-1",
                "channel_title": "Workshop Channel",
                "published_at": "2026-06-01T00:00:00Z",
                "views": 250000,
                "duration_s": 90.0,
                "is_short": True,
                "outlier_score": 8.0,
                "views_per_sub": 2.5,
            },
        }
    ],
    "quota_units_used": 104,
}

TREND_SUMMARY = {
    "id": REPORT_ID,
    "created_at": "2026-06-02T12:00:00Z",
    "source_provider": "youtube_data_api_v3",
    "source_license": "official_api",
    "queries": ["workshop"],
    "channel_id": None,
    "suggestion_count": 1,
    "quota_units_used": 104,
}

OUTLIER_REPORT = {
    "id": REPORT_ID,
    "created_at": "2026-06-02T12:00:00Z",
    "generated_at": "2026-06-02T12:00:00Z",
    "queries": ["workshop"],
    "candidates": [
        {
            "video_id": "sample-0000",
            "title": "French Cleat Tool Wall",
            "channel_id": "ch-1",
            "channel_title": "Workshop Channel",
            "views": 250000,
            "duration_s": 90.0,
            "published_at": "2026-06-01T00:00:00Z",
            "query": "workshop",
            "is_short": True,
            "channel_subscribers": 100000,
            "channel_median_views": 31250.0,
            "outlier_score": 8.0,
            "views_per_sub": 2.5,
        }
    ],
    "quota_units_used": 104,
}

OUTLIER_SUMMARY = {
    "id": REPORT_ID,
    "created_at": "2026-06-02T12:00:00Z",
    "queries": ["workshop"],
    "candidate_count": 1,
    "quota_units_used": 104,
}

REFERENCE_META = {
    "video_id": "sample-0000",
    "title": "Workshop storage",
    "channel_id": "ch-1",
    "channel_title": "Workshop Channel",
    "duration_s": 780.0,
    "views": 250000,
    "likes": 400,
    "comments": 12,
    "published_at": "2026-01-01T00:00:00Z",
    "tags": ["workshop", "storage"],
    "category_id": "26",
    "chapters": [{"start_s": 0, "title": "Intro"}, {"start_s": 754, "title": "Tools"}],
    "channel_subscribers": 123,
    "channel_video_count": 9,
    "quota_units_used": 2,
}

QUOTA_OUT = {
    "utc_day": "2026-06-02",
    "key_source": "server",
    "units_used": 106,
    "units_reserved": 0,
    "units_left": 194,
    "daily_limit": 300,
}


def _install_http_client(monkeypatch, handler):
    requests: list[tuple[str, str, bytes, dict[str, str]]] = []

    def record(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, str(request.url), request.content, dict(request.url.params)))
        return handler(request)

    http = httpx.Client(base_url="http://test.local", transport=httpx.MockTransport(record))
    client = Client(ClientConfig("http://test.local", "vs_test_key"), http=http)
    console = Console(force_terminal=False, no_color=True, width=120)
    monkeypatch.setattr(cli, "_client", lambda: client)
    monkeypatch.setattr(cli, "_console", lambda: console)
    return requests


def test_trends_suggest_json_and_human(monkeypatch, capsys):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/v1/intel/trends"
        return httpx.Response(201, json=TREND_REPORT)

    reqs = _install_http_client(monkeypatch, handler)
    code = cli.main(
        [
            "intel",
            "trends",
            "suggest",
            "workshop",
            "--per-query",
            "5",
            "--min-views",
            "5000",
            "--shorts",
            "only",
            "--max-topics",
            "8",
            "--channel-id",
            CHANNEL_ID,
            "--json",
        ]
    )
    assert code == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == TREND_REPORT
    assert len(captured.out.strip().splitlines()) == 1
    assert json.loads(reqs[0][2]) == {
        "queries": ["workshop"],
        "per_query": 5,
        "min_views": 5000,
        "shorts": "only",
        "max_topics": 8,
        "channel_id": CHANNEL_ID,
    }

    assert cli.main(["intel", "trends", "suggest", "workshop"]) == 0
    human = capsys.readouterr().out
    assert "French Cleat Tool Wall" in human
    assert "youtube_data_api_v3" in human


def test_trends_list_show_delete_and_404(monkeypatch, capsys):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/v1/intel/trends":
            return httpx.Response(200, json=[TREND_SUMMARY])
        if request.method == "GET" and request.url.path == f"/v1/intel/trends/{REPORT_ID}":
            return httpx.Response(200, json=TREND_REPORT)
        if request.method == "DELETE" and request.url.path == f"/v1/intel/trends/{REPORT_ID}":
            return httpx.Response(204)
        return httpx.Response(404, json={"detail": "Trend report not found"})

    _install_http_client(monkeypatch, handler)

    assert cli.main(["intel", "trends", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [TREND_SUMMARY]

    assert cli.main(["intel", "trends", "show", REPORT_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == TREND_REPORT

    assert cli.main(["intel", "trends", "delete", REPORT_ID, "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"deleted": True, "report_id": REPORT_ID}

    # Missing/cross-tenant report -> exit code 4, nothing on stdout
    missing = str(uuid.uuid4())
    assert cli.main(["intel", "trends", "show", missing, "--json"]) == cli_output.EXIT_NOT_FOUND
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "404" in captured.err


def test_outliers_discover_list_show_delete_and_error(monkeypatch, capsys):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/intel/outliers":
            return httpx.Response(201, json=OUTLIER_REPORT)
        if request.method == "GET" and request.url.path == "/v1/intel/outliers":
            return httpx.Response(200, json=[OUTLIER_SUMMARY])
        if request.method == "GET" and request.url.path == f"/v1/intel/outliers/{REPORT_ID}":
            return httpx.Response(200, json=OUTLIER_REPORT)
        if request.method == "DELETE" and request.url.path == f"/v1/intel/outliers/{REPORT_ID}":
            return httpx.Response(204)
        return httpx.Response(429, json={"detail": "quota exceeded"}, headers={"Retry-After": "120"})

    _install_http_client(monkeypatch, handler)

    assert cli.main(["intel", "outliers", "discover", "workshop", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == OUTLIER_REPORT

    assert cli.main(["intel", "outliers", "discover", "workshop"]) == 0
    assert "8.0x" in capsys.readouterr().out

    assert cli.main(["intel", "outliers", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [OUTLIER_SUMMARY]

    assert cli.main(["intel", "outliers", "show", REPORT_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == OUTLIER_REPORT

    assert cli.main(["intel", "outliers", "delete", REPORT_ID, "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"deleted": True, "report_id": REPORT_ID}

    # 429 maps to EXIT_RATE_LIMITED
    assert cli.main(["intel", "outliers", "show", str(uuid.uuid4()), "--json"]) == cli_output.EXIT_RATE_LIMITED
    assert capsys.readouterr().out == ""


def test_reference_and_quota_json_and_human(monkeypatch, capsys):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/intel/reference":
            assert request.url.params["url"] == "sample-0000"
            return httpx.Response(200, json=REFERENCE_META)
        if request.url.path == "/v1/intel/quota":
            return httpx.Response(200, json=QUOTA_OUT)
        return httpx.Response(404)

    _install_http_client(monkeypatch, handler)

    assert cli.main(["intel", "reference", "sample-0000", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == REFERENCE_META

    assert cli.main(["intel", "reference", "sample-0000"]) == 0
    out = capsys.readouterr().out
    assert "Workshop storage" in out and "Tools" in out

    assert cli.main(["intel", "quota", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == QUOTA_OUT

    assert cli.main(["intel", "quota"]) == 0
    assert "key_source=server" in capsys.readouterr().out


def test_youtube_key_set_from_file_stdin_env_and_clear(monkeypatch, tmp_path: Path, capsys):
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "PUT"
        assert request.url.path == "/v1/intel/youtube-key"
        sent.append(json.loads(request.content))
        return httpx.Response(204)

    _install_http_client(monkeypatch, handler)

    key_file = tmp_path / "yt.key"
    key_file.write_text("my-youtube-key-file\n", encoding="utf-8")
    assert cli.main(["intel", "youtube-key", "set", "--key-file", str(key_file), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"configured": True, "key_source": "tenant"}
    assert sent[-1] == {"api_key": "my-youtube-key-file"}

    monkeypatch.setattr("sys.stdin", io.StringIO("my-youtube-key-stdin\n"))
    assert cli.main(["intel", "youtube-key", "set", "--key-stdin", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"configured": True, "key_source": "tenant"}
    assert sent[-1] == {"api_key": "my-youtube-key-stdin"}

    monkeypatch.setenv("VS_YOUTUBE_DATA_API_KEY", "my-youtube-key-env")
    assert cli.main(["intel", "youtube-key", "set", "--from-env", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"configured": True, "key_source": "tenant"}
    assert sent[-1] == {"api_key": "my-youtube-key-env"}

    assert cli.main(["intel", "youtube-key", "clear", "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"configured": False}
    assert sent[-1] == {"api_key": None}

    # Non-TTY without any key source fails cleanly without prompting
    assert cli.main(["intel", "youtube-key", "set", "--no-input", "--json"]) != 0
    assert capsys.readouterr().out == ""


def test_intel_help_exposes_subcommands(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["intel", "--help"])
    assert exc.value.code == 0
    text = capsys.readouterr().out
    for name in ("trends", "outliers", "reference", "quota", "youtube-key"):
        assert name in text
