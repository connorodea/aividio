"""CLI unit tests for `video-studio youtube-analytics ...` (VS-12-007) using mocked HTTP Client."""

from __future__ import annotations

import json

import pytest

from tests.test_cli_more import FakeClient, _out, console, use_client  # noqa: F401
from video_studio import cli, cli_output
from video_studio.client import ClientError

JOB_ID = "11111111-1111-4111-8111-111111111111"
PUB_ID = "22222222-2222-4222-8222-222222222222"
REC_ID = "33333333-3333-4333-8333-333333333333"
CH_ID = "44444444-4444-4444-8444-444444444444"

SHORT_BUCKET = {
    "video_format": "short",
    "video_count": 1,
    "total_views": 4200,
    "total_watch_time_minutes": 180.5,
    "weighted_avg_view_duration_seconds": 36.2,
    "total_subscribers_gained": 25,
    "total_subscribers_lost": 2,
    "net_subscribers_gained": 23,
    "videos_with_retention": 1,
    "total_impressions": None,
    "weighted_impressions_ctr": None,
}

LONG_BUCKET = {
    "video_format": "long_form",
    "video_count": 1,
    "total_views": 1200,
    "total_watch_time_minutes": 340.0,
    "weighted_avg_view_duration_seconds": 170.0,
    "total_subscribers_gained": 40,
    "total_subscribers_lost": 3,
    "net_subscribers_gained": 37,
    "videos_with_retention": 1,
    "total_impressions": 15000,
    "weighted_impressions_ctr": 6.4,
}

SUMMARY = {
    "tenant_id": "99999999-9999-4999-8999-999999999999",
    "shorts": SHORT_BUCKET,
    "long_form": LONG_BUCKET,
    "schema_version": "youtube_analytics.v1",
    "metric_definitions": {
        "views": {
            "name": "views",
            "youtube_metric": "views",
            "unit": "count",
            "aggregation": "sum",
            "description": "Views",
        },
    },
}

RECORD = {
    "record_id": REC_ID,
    "tenant_id": "99999999-9999-4999-8999-999999999999",
    "external_video_id": "yt_long_01",
    "publication_id": PUB_ID,
    "job_id": JOB_ID,
    "channel_profile_id": CH_ID,
    "video_format": "long_form",
    "period_start": "2026-11-01",
    "period_end": "2026-11-28",
    "retrieved_at": "2026-12-01T12:00:00+00:00",
    "views": 1200,
    "watch_time_minutes": 340.0,
    "avg_view_duration_seconds": 170.0,
    "avg_view_percentage": 56.7,
    "subscribers_gained": 40,
    "subscribers_lost": 3,
    "net_subscribers_gained": 37,
    "likes": 110,
    "comments": 14,
    "shares": 9,
    "impressions": 15000,
    "impressions_ctr": 6.4,
    "retention_available": True,
    "retention_curve": [
        {"elapsed_ratio": 0.0, "audience_watch_ratio": 1.0, "relative_retention_performance": 0.62},
        {"elapsed_ratio": 0.5, "audience_watch_ratio": 0.54, "relative_retention_performance": 0.58},
    ],
    "schema_version": "youtube_analytics.v1",
    "metric_definitions": SUMMARY["metric_definitions"],
}

LIST_RESP = {
    "count": 1,
    "records": [RECORD],
    "summary": SUMMARY,
    "schema_version": "youtube_analytics.v1",
    "metric_definitions": SUMMARY["metric_definitions"],
}

JOB_RESP = {
    "job_id": JOB_ID,
    "count": 1,
    "records": [RECORD],
    "summary": SUMMARY,
    "schema_version": "youtube_analytics.v1",
    "metric_definitions": SUMMARY["metric_definitions"],
}

INGEST_DRY = {
    "dry_run": True,
    "period_start": "2026-11-01",
    "period_end": "2026-11-28",
    "retrieved_at": "2026-12-01T12:00:00+00:00",
    "targeted_count": 1,
    "ingested_count": 0,
    "failed_count": 0,
    "targets": [
        {
            "publication_id": PUB_ID,
            "job_id": JOB_ID,
            "channel_profile_id": CH_ID,
            "youtube_channel_id": "UC_ALPHA_12345678901234",
            "external_video_id": "yt_long_01",
            "video_format": "long_form",
            "credential_configured": True,
        }
    ],
    "outcomes": [],
    "records": [],
    "summary": SUMMARY,
    "schema_version": "youtube_analytics.v1",
    "metric_definitions": SUMMARY["metric_definitions"],
}

INGEST_LIVE = {
    "dry_run": False,
    "period_start": "2026-11-01",
    "period_end": "2026-11-28",
    "retrieved_at": "2026-12-01T12:00:00+00:00",
    "targeted_count": 1,
    "ingested_count": 1,
    "failed_count": 0,
    "targets": [],
    "outcomes": [
        {
            "publication_id": PUB_ID,
            "job_id": JOB_ID,
            "external_video_id": "yt_long_01",
            "video_format": "long_form",
            "record_id": REC_ID,
            "ok": True,
            "retention_available": True,
            "error": None,
        }
    ],
    "records": [RECORD],
    "summary": SUMMARY,
    "schema_version": "youtube_analytics.v1",
    "metric_definitions": SUMMARY["metric_definitions"],
}

DEFINITIONS_RESP = {
    "schema_version": "youtube_analytics.v1",
    "metric_definitions": SUMMARY["metric_definitions"],
}


def test_youtube_analytics_list_json_and_human(console, use_client, capsys):  # noqa: F811
    fake = use_client(FakeClient(youtube_analytics=LIST_RESP))
    rc = cli.main(
        [
            "youtube-analytics",
            "list",
            "--video-format",
            "long_form",
            "--job-id",
            JOB_ID,
            "--publication-id",
            PUB_ID,
            "--channel-id",
            CH_ID,
            "--start-date",
            "2026-11-01",
            "--end-date",
            "2026-11-28",
            "--limit",
            "25",
            "--json",
        ]
    )
    assert rc == 0
    assert fake.calls[0] == (
        "youtube_analytics",
        (),
        {
            "video_format": "long_form",
            "job_id": JOB_ID,
            "publication_id": PUB_ID,
            "channel_profile_id": CH_ID,
            "period_start": "2026-11-01",
            "period_end": "2026-11-28",
            "limit": 25,
        },
    )
    doc = json.loads(capsys.readouterr().out)
    assert doc["count"] == 1
    assert doc["summary"]["shorts"]["weighted_impressions_ctr"] is None
    assert doc["summary"]["long_form"]["weighted_impressions_ctr"] == 6.4

    rc_human = cli.main(["youtube-analytics", "list"])
    assert rc_human == 0
    rendered = _out(console)
    assert "yt_long_01" in rendered and "6.40%" in rendered


def test_youtube_analytics_summary_json_and_human(console, use_client, capsys):  # noqa: F811
    fake = use_client(FakeClient(youtube_analytics_summary=SUMMARY))
    rc = cli.main(
        [
            "youtube-analytics",
            "summary",
            "--channel-id",
            CH_ID,
            "--start-date",
            "2026-11-01",
            "--end-date",
            "2026-11-28",
            "--json",
        ]
    )
    assert rc == 0
    assert fake.calls[0] == (
        "youtube_analytics_summary",
        (),
        {"channel_profile_id": CH_ID, "period_start": "2026-11-01", "period_end": "2026-11-28"},
    )
    doc = json.loads(capsys.readouterr().out)
    assert doc["shorts"]["video_format"] == "short"
    assert doc["shorts"]["total_impressions"] is None
    assert doc["long_form"]["video_format"] == "long_form"

    rc_human = cli.main(["youtube-analytics", "summary"])
    assert rc_human == 0
    assert "4200" in _out(console)


def test_youtube_analytics_job_and_404(console, use_client, capsys):  # noqa: F811
    fake = use_client(FakeClient(youtube_job_analytics=JOB_RESP))
    rc = cli.main(["youtube-analytics", "job", JOB_ID, "--json"])
    assert rc == 0
    assert fake.calls[0] == ("youtube_job_analytics", (JOB_ID,), {})
    assert json.loads(capsys.readouterr().out)["job_id"] == JOB_ID

    rc_human = cli.main(["youtube-analytics", "job", JOB_ID])
    assert rc_human == 0
    assert JOB_ID in _out(console)

    use_client(FakeClient(youtube_job_analytics=ClientError("HTTP 404: Job not found", status=404)))
    rc_err = cli.main(["youtube-analytics", "job", JOB_ID, "--json"])
    assert rc_err == cli_output.EXIT_NOT_FOUND
    assert json.loads(capsys.readouterr().err)["code"] == "not_found"


def test_youtube_analytics_show_json_human_and_404(console, use_client, capsys):  # noqa: F811
    fake = use_client(FakeClient(youtube_analytics_record=RECORD))
    rc = cli.main(["youtube-analytics", "show", REC_ID, "--json"])
    assert rc == 0
    assert fake.calls[0] == ("youtube_analytics_record", (REC_ID,), {})
    doc = json.loads(capsys.readouterr().out)
    assert doc["record_id"] == REC_ID
    assert len(doc["retention_curve"]) == 2

    rc_human = cli.main(["youtube-analytics", "show", REC_ID])
    assert rc_human == 0
    out = _out(console)
    assert "yt_long_01" in out and "0.540" in out

    use_client(FakeClient(youtube_analytics_record=ClientError("HTTP 404: record not found", status=404)))
    assert cli.main(["youtube-analytics", "show", REC_ID, "--json"]) == cli_output.EXIT_NOT_FOUND


def test_youtube_analytics_definitions_json_and_human(console, use_client, capsys):  # noqa: F811
    fake = use_client(FakeClient(youtube_analytics_definitions=DEFINITIONS_RESP))
    rc = cli.main(["youtube-analytics", "definitions", "--json"])
    assert rc == 0
    assert fake.calls[0] == ("youtube_analytics_definitions", (), {})
    assert json.loads(capsys.readouterr().out)["schema_version"] == "youtube_analytics.v1"

    rc_human = cli.main(["youtube-analytics", "definitions"])
    assert rc_human == 0
    assert "youtube_analytics.v1" in _out(console)


def test_youtube_analytics_ingest_approval_dry_run_and_live(console, use_client, capsys):  # noqa: F811
    fake = use_client(FakeClient(ingest_youtube_analytics=INGEST_DRY))

    # Missing both --yes and --dry-run exits with EXIT_USAGE without calling HTTP.
    rc_missing = cli.main(["youtube-analytics", "ingest", "--json"])
    assert rc_missing == cli_output.EXIT_USAGE
    assert fake.calls == []
    assert json.loads(capsys.readouterr().err)["code"] == "usage_error"

    # --dry-run previews targets without live approval.
    rc_dry = cli.main(["youtube-analytics", "ingest", "--dry-run", "--job-id", JOB_ID, "--json"])
    assert rc_dry == 0
    sent_dry = fake.calls[-1][1][0]
    assert sent_dry["dry_run"] is True
    assert sent_dry["approve_live_pull"] is False
    assert sent_dry["job_id"] == JOB_ID
    assert json.loads(capsys.readouterr().out)["dry_run"] is True

    rc_dry_human = cli.main(["youtube-analytics", "ingest", "--dry-run"])
    assert rc_dry_human == 0
    assert "dry-run preview" in _out(console)
    capsys.readouterr()

    # --yes approves live pull with explicit dates, no-retention, fail-fast.
    fake_live = use_client(FakeClient(ingest_youtube_analytics=INGEST_LIVE))
    rc_live = cli.main(
        [
            "youtube-analytics",
            "ingest",
            "--yes",
            "--start-date",
            "2026-11-01",
            "--end-date",
            "2026-11-28",
            "--publication-id",
            PUB_ID,
            "--channel-id",
            CH_ID,
            "--no-retention",
            "--fail-fast",
            "--json",
        ]
    )
    assert rc_live == 0
    sent_live = fake_live.calls[0][1][0]
    assert sent_live == {
        "days": 28,
        "include_retention": False,
        "approve_live_pull": True,
        "dry_run": False,
        "partial_ok": False,
        "start_date": "2026-11-01",
        "end_date": "2026-11-28",
        "publication_id": PUB_ID,
        "channel_profile_id": CH_ID,
    }
    doc = json.loads(capsys.readouterr().out)
    assert doc["ingested_count"] == 1

    rc_live_human = cli.main(["youtube-analytics", "ingest", "--yes"])
    assert rc_live_human == 0
    assert "ingested=1" in _out(console)


def test_youtube_analytics_invalid_date_rejected(use_client):  # noqa: F811
    use_client(FakeClient())
    with pytest.raises(SystemExit) as exc:
        cli.main(["youtube-analytics", "ingest", "--yes", "--start-date", "not-a-date"])
    assert exc.value.code == 2


def test_youtube_analytics_help_whop_style(capsys, monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    with pytest.raises(SystemExit) as exc:
        cli.main(["youtube-analytics", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "video-studio youtube-analytics" in out
    for sub in ("list", "summary", "job", "show", "ingest", "definitions"):
        assert f"  {sub}" in out
