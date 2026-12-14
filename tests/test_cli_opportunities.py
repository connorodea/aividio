"""CLI tests for `video-studio opportunities` (VS-15-008): HTTP mocked via httpx.MockTransport."""

from __future__ import annotations

import io
import json
import uuid

import httpx
from rich.console import Console

from video_studio import cli
from video_studio.client import Client, ClientConfig

REPORT_ID = str(uuid.uuid4())
CHANNEL_ID = str(uuid.uuid4())

ENVELOPE = {
    "format": "illustrated-explainer",
    "programmatic_min_usd": 5.0,
    "programmatic_max_usd": 25.0,
    "generative_min_usd": 40.0,
    "generative_max_usd": 120.0,
    "preferred_mode": "programmatic",
    "max_budget_usd": 100.0,
    "updated_at": "2026-06-15T12:00:00Z",
}

REPORT = {
    "id": REPORT_ID,
    "created_at": "2026-06-15T12:00:00Z",
    "generated_at": "2026-06-15T12:00:00Z",
    "channel_id": CHANNEL_ID,
    "provider": "offline",
    "input_hash": "a" * 64,
    "ranked": [
        {
            "rank": 1,
            "overall_score": 81.4,
            "topic": "Panama Canal lock physics",
            "audience": "Engineering learners",
            "original_angle": "Water-volume cutaway animation",
            "comparable_evidence_ids": ["c1", "c2", "c3"],
            "estimated_effort": {
                "production_mode": "programmatic",
                "effort_tier": "low",
                "estimated_programmatic_cost_usd": 12.0,
                "estimated_generative_cost_usd": 0.0,
                "estimated_total_cost_usd": 12.0,
                "estimated_hours": 3.0,
                "summary": "programmatic (low effort)",
            },
            "format": "illustrated-explainer",
            "confidence": {
                "score": 0.65,
                "level": "medium",
                "basis": "n=3 comparable videos; demand_buckets=12; declared format cost envelope matched",
            },
            "rationale": "Outlier 5.0x against 3 comparable videos.",
            "outlier_score": 5.0,
            "comparable_median_views": 60000.0,
            "comparable_count": 3,
            "age_bucket": "7-30d",
            "channel_scale": "mid",
            "competition_score": 0.08,
            "competing_video_count": 3,
            "demand_level": 75.0,
            "seasonality_score": 0.78,
            "seasonality_index": 1.3,
            "production_suitability_score": 0.88,
            "input_hash": "b" * 64,
        }
    ],
    "unranked": [
        {
            "topic": "Undeclared format topic",
            "format": "unconfigured-format",
            "audience": "Engineering learners",
            "original_angle": "No envelope",
            "reason": "format declares no cost envelope",
            "outlier_score": 4.2,
            "comparable_median_views": 50000.0,
            "comparable_count": 2,
            "comparable_evidence_ids": ["u1", "u2"],
            "age_bucket": "7-30d",
            "channel_scale": "mid",
            "competition_score": 0.05,
            "seasonality_score": 0.6,
            "production_suitability_score": None,
            "input_hash": "c" * 64,
        }
    ],
}

REPORT_SUMMARY = {
    "id": REPORT_ID,
    "created_at": "2026-06-15T12:00:00Z",
    "channel_id": CHANNEL_ID,
    "provider": "offline",
    "input_hash": "a" * 64,
    "ranked_count": 1,
    "unranked_count": 1,
}


def _install_http_client(monkeypatch, handler):
    requests: list[tuple[str, str, bytes]] = []

    def record(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, str(request.url), request.content))
        return handler(request)

    http = httpx.Client(base_url="http://test.local", transport=httpx.MockTransport(record))
    client = Client(ClientConfig("http://test.local", "vs_test_key"), http=http)
    console = Console(force_terminal=False, no_color=True, width=120)
    monkeypatch.setattr(cli, "_client", lambda: client)
    monkeypatch.setattr(cli, "_console", lambda: console)
    return requests


def test_envelopes_set_list_show_delete_json_and_human(monkeypatch, capsys):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT" and request.url.path == "/v1/intel/format-envelopes/illustrated-explainer":
            return httpx.Response(200, json=ENVELOPE)
        if request.method == "GET" and request.url.path == "/v1/intel/format-envelopes":
            return httpx.Response(200, json=[ENVELOPE])
        if request.method == "GET" and request.url.path == "/v1/intel/format-envelopes/illustrated-explainer":
            return httpx.Response(200, json=ENVELOPE)
        if request.method == "DELETE" and request.url.path == "/v1/intel/format-envelopes/illustrated-explainer":
            return httpx.Response(204)
        return httpx.Response(404, json={"detail": "Format cost envelope not found"})

    reqs = _install_http_client(monkeypatch, handler)

    code = cli.main(
        [
            "opportunities",
            "envelopes",
            "set",
            "illustrated-explainer",
            "--prog-min",
            "5",
            "--prog-max",
            "25",
            "--gen-min",
            "40",
            "--gen-max",
            "120",
            "--preferred-mode",
            "programmatic",
            "--max-budget",
            "100",
            "--json",
        ]
    )
    assert code == 0
    out = capsys.readouterr().out
    assert json.loads(out) == ENVELOPE
    assert len(out.strip().splitlines()) == 1
    assert json.loads(reqs[0][2]) == {
        "programmatic_min_usd": 5.0,
        "programmatic_max_usd": 25.0,
        "generative_min_usd": 40.0,
        "generative_max_usd": 120.0,
        "preferred_mode": "programmatic",
        "max_budget_usd": 100.0,
    }

    assert cli.main(["opportunities", "envelopes", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [ENVELOPE]

    assert cli.main(["opportunities", "envelopes", "show", "illustrated-explainer", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == ENVELOPE

    assert cli.main(["opportunities", "envelopes", "show", "illustrated-explainer"]) == 0
    assert "illustrated-explainer" in capsys.readouterr().out

    assert cli.main(["opportunities", "envelopes", "delete", "illustrated-explainer", "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"deleted": True, "format": "illustrated-explainer"}

    # Missing envelope -> non-zero exit
    assert cli.main(["opportunities", "envelopes", "show", "missing", "--json"]) != 0
    capsys.readouterr()


def test_opportunities_rank_list_show_delete(monkeypatch, tmp_path, capsys):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/intel/opportunities/rank":
            return httpx.Response(201, json=REPORT)
        if request.method == "GET" and request.url.path == "/v1/intel/opportunities":
            return httpx.Response(200, json=[REPORT_SUMMARY])
        if request.method == "GET" and request.url.path == f"/v1/intel/opportunities/{REPORT_ID}":
            return httpx.Response(200, json=REPORT)
        if request.method == "DELETE" and request.url.path == f"/v1/intel/opportunities/{REPORT_ID}":
            return httpx.Response(204)
        return httpx.Response(404, json={"detail": "Opportunity report not found"})

    reqs = _install_http_client(monkeypatch, handler)
    payload_file = tmp_path / "rank_input.json"
    payload_data = {
        "candidates": [
            {
                "topic": "Panama Canal lock physics",
                "audience": "Engineering learners",
                "original_angle": "Water-volume cutaway animation",
                "format": "illustrated-explainer",
                "views": 300000,
                "age_days": 14,
                "channel_subscribers": 200000,
            }
        ]
    }
    payload_file.write_text(json.dumps(payload_data), encoding="utf-8")

    code = cli.main(
        [
            "opportunities",
            "rank",
            "--input",
            str(payload_file),
            "--channel-id",
            CHANNEL_ID,
            "--use-offline-provider",
            "--json",
        ]
    )
    assert code == 0
    raw = capsys.readouterr().out
    assert json.loads(raw) == REPORT
    assert len(raw.strip().splitlines()) == 1
    sent = json.loads(reqs[0][2])
    assert sent["channel_id"] == CHANNEL_ID
    assert sent["use_offline_provider"] is True
    assert len(sent["candidates"]) == 1

    # Stdin input + human output
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload_data)))
    assert cli.main(["opportunities", "rank", "--input-stdin", "--use-offline-provider"]) == 0
    human = capsys.readouterr().out
    assert "Panama" in human
    assert "Canal" in human
    assert "format declares no cost envelope" in human

    # List, show, delete
    assert cli.main(["opportunities", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [REPORT_SUMMARY]

    assert cli.main(["opportunities", "show", REPORT_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == REPORT

    assert cli.main(["opportunities", "delete", REPORT_ID, "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"deleted": True, "report_id": REPORT_ID}

    # 404 returns non-zero
    assert cli.main(["opportunities", "show", str(uuid.uuid4()), "--json"]) != 0
    capsys.readouterr()

    # Malformed stdin returns non-zero without making an HTTP call
    before = len(reqs)
    monkeypatch.setattr("sys.stdin", io.StringIO("{not valid json"))
    assert cli.main(["opportunities", "rank", "--input-stdin", "--json"]) != 0
    assert len(reqs) == before
    capsys.readouterr()
