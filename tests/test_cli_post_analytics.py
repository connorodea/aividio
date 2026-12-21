"""CLI unit tests for `video-studio post-analytics ...` (VS-09-002) using mocked HTTP Client."""

from __future__ import annotations

import json

import pytest

from tests.test_cli_more import FakeClient, _out, console, use_client  # noqa: F401
from video_studio import cli, cli_output
from video_studio.client import ClientError

EXP_ID = "44444444-4444-4444-8444-444444444444"
PUB_ID = "33333333-3333-4333-8333-333333333333"

POST_SUMMARY = {
    "window_days": 14,
    "platform": "youtube",
    "posts": [
        {
            "publication_id": PUB_ID,
            "platform": "youtube",
            "external_post_id": "yt_123",
            "post_url": None,
            "job_id": "11111111-1111-4111-8111-111111111111",
            "experiment_id": EXP_ID,
            "variant_key": "A",
            "title": "Hook A",
            "state": "published",
            "views": 300,
            "watch_seconds": 1500.0,
            "avg_watch_s": 5.0,
            "likes": 35,
            "comments": 6,
            "shares": 3,
            "impressions": 1000,
            "ctr": 0.3,
            "engagement_rate": 44 / 300,
            "last_synced_at": "2026-12-13T10:00:00+00:00",
            "last_sync_error": None,
        }
    ],
    "totals": {
        "views": 300,
        "watch_seconds": 1500.0,
        "avg_watch_s": 5.0,
        "likes": 35,
        "comments": 6,
        "shares": 3,
        "impressions": 1000,
        "ctr": 0.3,
        "engagement_rate": 44 / 300,
    },
    "by_platform": {},
    "daily": [],
}

PUB_DETAIL = {
    "window_days": 30,
    "publication_id": PUB_ID,
    "platform": "youtube",
    "external_post_id": "yt_123",
    "totals": POST_SUMMARY["totals"],
    "daily": [
        {
            "date": "2026-12-12",
            "views": 300,
            "watch_seconds": 1500.0,
            "likes": 35,
            "comments": 6,
            "shares": 3,
            "impressions": 1000,
            "ctr": 0.3,
        }
    ],
}

SYNC_DRY = {
    "dry_run": True,
    "start_date": "2026-12-01",
    "end_date": "2026-12-13",
    "targeted_count": 1,
    "synced_count": 0,
    "failed_count": 0,
    "targets": [
        {
            "publication_id": PUB_ID,
            "platform": "youtube",
            "external_post_id": "yt_123",
            "variant_key": "A",
            "credential_configured": True,
        }
    ],
    "outcomes": [],
}

SYNC_LIVE = {
    "dry_run": False,
    "experiment_id": EXP_ID,
    "start_date": "2026-12-01",
    "end_date": "2026-12-13",
    "targeted_count": 1,
    "synced_count": 1,
    "failed_count": 0,
    "targets": [],
    "outcomes": [
        {
            "publication_id": PUB_ID,
            "platform": "youtube",
            "variant_key": "A",
            "ok": True,
            "synced_days": 2,
            "error": None,
        }
    ],
    "experiment": {"id": EXP_ID, "results": {"winner": "A", "p": 0.0021, "reason": None}},
}


def test_post_analytics_stats_json_and_human(console, use_client, capsys):  # noqa: F811
    fake = use_client(FakeClient(post_analytics=POST_SUMMARY))
    rc = cli.main(["post-analytics", "stats", "--days", "14", "--platform", "youtube", "--json"])
    assert rc == 0
    assert fake.calls[0] == ("post_analytics", (), {"days": 14, "platform": "youtube"})
    doc = json.loads(capsys.readouterr().out)
    assert doc["totals"]["views"] == 300

    rc2 = cli.main(["post-analytics", "stats", "--days", "14"])
    assert rc2 == 0
    assert "300 views" in _out(console)


def test_post_analytics_show_json_and_404(console, use_client, capsys):  # noqa: F811
    fake = use_client(FakeClient(post_analytics_item=PUB_DETAIL))
    rc = cli.main(["post-analytics", "show", PUB_ID, "--days", "7", "--json"])
    assert rc == 0
    assert fake.calls[0] == ("post_analytics_item", (PUB_ID,), {"days": 7})
    assert json.loads(capsys.readouterr().out)["publication_id"] == PUB_ID

    rc_human = cli.main(["post-analytics", "show", PUB_ID])
    assert rc_human == 0
    assert "yt_123" in _out(console)

    use_client(FakeClient(post_analytics_item=ClientError("HTTP 404: publication not found", status=404)))
    rc_err = cli.main(["post-analytics", "show", PUB_ID, "--json"])
    assert rc_err == cli_output.EXIT_NOT_FOUND
    err = json.loads(capsys.readouterr().err)
    assert err["code"] == "not_found"


def test_post_analytics_sync_requires_yes_or_dry_run(console, use_client, capsys):  # noqa: F811
    fake = use_client(FakeClient(sync_post_analytics=SYNC_DRY))
    # Missing both --yes and --dry-run fails with EXIT_USAGE without making any HTTP call.
    rc = cli.main(["post-analytics", "sync", "--json"])
    assert rc == cli_output.EXIT_USAGE
    assert fake.calls == []
    assert json.loads(capsys.readouterr().err)["code"] == "usage_error"

    # --dry-run sends dry_run=True, approve_live_pull=False.
    rc_dry = cli.main(["post-analytics", "sync", "--dry-run", "--platform", "youtube", "--json"])
    assert rc_dry == 0
    assert fake.calls[-1][1][0]["dry_run"] is True
    assert fake.calls[-1][1][0]["approve_live_pull"] is False
    assert json.loads(capsys.readouterr().out)["dry_run"] is True

    # --yes sends approve_live_pull=True, dry_run=False, and supports explicit dates + fail-fast.
    rc_live = cli.main(
        [
            "post-analytics",
            "sync",
            "--yes",
            "--start-date",
            "2026-12-01",
            "--end-date",
            "2026-12-13",
            "--publication-id",
            PUB_ID,
            "--fail-fast",
            "--json",
        ]
    )
    assert rc_live == 0
    sent = fake.calls[-1][1][0]
    assert sent["approve_live_pull"] is True
    assert sent["dry_run"] is False
    assert sent["partial_ok"] is False
    assert sent["start_date"] == "2026-12-01"
    assert sent["end_date"] == "2026-12-13"
    assert sent["publication_id"] == PUB_ID


def test_post_analytics_bind_list_and_sync_experiment(console, use_client, capsys):  # noqa: F811
    fake = use_client(
        FakeClient(
            bind_experiment_publication={
                "publication_id": PUB_ID,
                "experiment_id": EXP_ID,
                "variant_key": "A",
                "platform": "youtube",
            },
            experiment_publications={"experiment_id": EXP_ID, "publications": POST_SUMMARY["posts"]},
            sync_experiment_analytics=SYNC_LIVE,
        )
    )
    rc_bind = cli.main(["post-analytics", "bind", EXP_ID, "--publication", PUB_ID, "--variant", "A", "--json"])
    assert rc_bind == 0
    assert fake.calls[0] == ("bind_experiment_publication", (EXP_ID, {"publication_id": PUB_ID, "variant": "A"}), {})
    assert json.loads(capsys.readouterr().out)["variant_key"] == "A"

    rc_list = cli.main(["post-analytics", "list-experiment", EXP_ID, "--json"])
    assert rc_list == 0
    assert json.loads(capsys.readouterr().out)["experiment_id"] == EXP_ID

    rc_unapproved = cli.main(["post-analytics", "sync-experiment", EXP_ID, "--json"])
    assert rc_unapproved == cli_output.EXIT_USAGE
    assert capsys.readouterr().err

    rc_sync = cli.main(["post-analytics", "sync-experiment", EXP_ID, "--yes", "--json"])
    assert rc_sync == 0
    assert json.loads(capsys.readouterr().out)["experiment"]["results"]["winner"] == "A"

    rc_sync_human = cli.main(["post-analytics", "sync-experiment", EXP_ID, "--yes"])
    assert rc_sync_human == 0
    assert "winner: A" in _out(console)


def test_post_analytics_invalid_date_rejected(use_client):  # noqa: F811
    use_client(FakeClient())
    with pytest.raises(SystemExit) as exc:
        cli.main(["post-analytics", "sync", "--yes", "--start-date", "not-a-date"])
    assert exc.value.code == 2
