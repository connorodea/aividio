"""CLI unit tests for `video-studio retention-timeline ...` (VS-15-011) using mocked HTTP Client."""

from __future__ import annotations

import json
from pathlib import Path

from tests.test_cli_more import FakeClient, _out, console, use_client  # noqa: F401
from video_studio import cli, cli_output
from video_studio.client import ClientError

JOB_ID = "11111111-1111-4111-8111-111111111111"
PUB_ID = "22222222-2222-4222-8222-222222222222"
REC_ID = "33333333-3333-4333-8333-333333333333"
SNAP_ID = "44444444-4444-4444-8444-444444444444"
TENANT_ID = "99999999-9999-4999-8999-999999999999"

DEFS_RESP = {
    "schema_version": "retention_timeline.v1",
    "format_spec_schema_version": "retention_format_spec.v1",
    "metric_definitions": {
        "audience_watch_ratio": {
            "name": "audience_watch_ratio",
            "source_metric": "audienceWatchRatio",
            "unit": "ratio",
            "aggregation": "point_series",
            "description": "Audience watch ratio along timeline.",
        },
        "hook_retention": {
            "name": "hook_retention",
            "source_metric": "audienceWatchRatio[0..format_spec.hook_window_s]",
            "unit": "ratio",
            "aggregation": "window_end_and_mean",
            "description": "Hook retention over format spec hook window.",
        },
    },
}

SPEC_ITEM = {
    "id": "55555555-5555-4555-8555-555555555555",
    "tenant_id": TENANT_ID,
    "format_key": "short",
    "hook_window_s": 3.0,
    "opening_segment_window_s": 10.0,
    "description": "Shorts 3s hook",
    "spec_metadata": {},
    "spec_version": "retention_format_spec.v1",
    "created_at": "2026-12-13T18:00:00+00:00",
    "updated_at": "2026-12-13T18:00:00+00:00",
}

SNAPSHOT = {
    "snapshot_id": SNAP_ID,
    "tenant_id": TENANT_ID,
    "external_video_id": "yt_short_01",
    "publication_id": PUB_ID,
    "job_id": JOB_ID,
    "youtube_analytics_record_id": REC_ID,
    "format_key": "short",
    "format_spec": {"format_key": "short", "hook_window_s": 3.0, "opening_segment_window_s": 10.0},
    "video_duration_ms": 30_000,
    "video_duration_s": 30.0,
    "configured_hook_window_s": 3.0,
    "effective_hook_window_s": 3.0,
    "opening_segment_window_s": 10.0,
    "retention_status": "available",
    "retention_available": True,
    "source": "youtube_analytics_v2",
    "retrieved_at": "2026-12-13T18:00:00+00:00",
    "period_start": "2026-11-01",
    "period_end": "2026-11-28",
    "point_count": 2,
    "hook_retention_ratio": 0.85,
    "opening_segment_retention_ratio": 0.72,
    "hook_summary": {
        "status": "available",
        "window_start_s": 0.0,
        "window_end_s": 3.0,
        "configured_window_s": 3.0,
        "derived_from_timeline": False,
        "point_count": 2,
        "start_watch_ratio": 1.0,
        "end_watch_ratio": 0.85,
        "mean_watch_ratio": 0.925,
        "min_watch_ratio": 0.85,
        "drop_off_ratio": 0.15,
        "covered_event_ids": ["scene_0"],
    },
    "opening_segment_summary": None,
    "timeline_events": [
        {
            "event_id": "scene_0",
            "event_kind": "scene",
            "start_ms": 0,
            "end_ms": 3_000,
            "start_s": 0.0,
            "end_s": 3.0,
            "label": "Hook",
            "asset_id": "a0",
            "beat_id": None,
        }
    ],
    "event_summaries": [
        {
            "event_id": "scene_0",
            "event_kind": "scene",
            "start_ms": 0,
            "end_ms": 3_000,
            "start_s": 0.0,
            "end_s": 3.0,
            "label": "Hook",
            "asset_id": "a0",
            "beat_id": None,
            "in_hook_window": True,
            "in_opening_segment": True,
            "retention_status": "available",
            "point_count": 2,
            "start_watch_ratio": 1.0,
            "end_watch_ratio": 0.85,
            "mean_watch_ratio": 0.925,
            "min_watch_ratio": 0.85,
            "drop_off_ratio": 0.15,
        }
    ],
    "mapped_points": [
        {
            "time_ms": 0,
            "time_s": 0.0,
            "elapsed_ratio": 0.0,
            "audience_watch_ratio": 1.0,
            "relative_retention_performance": 0.72,
            "timeline_event_id": "scene_0",
            "timeline_event_kind": "scene",
            "in_hook_window": True,
            "in_opening_segment": True,
            "retrieved_at": "2026-12-13T18:00:00+00:00",
            "metric_definition": DEFS_RESP["metric_definitions"]["audience_watch_ratio"],
        },
        {
            "time_ms": 3_000,
            "time_s": 3.0,
            "elapsed_ratio": 0.1,
            "audience_watch_ratio": 0.85,
            "relative_retention_performance": 0.66,
            "timeline_event_id": "scene_0",
            "timeline_event_kind": "scene",
            "in_hook_window": True,
            "in_opening_segment": True,
            "retrieved_at": "2026-12-13T18:00:00+00:00",
            "metric_definition": DEFS_RESP["metric_definitions"]["audience_watch_ratio"],
        },
    ],
    "schema_version": "retention_timeline.v1",
    "metric_definitions": DEFS_RESP["metric_definitions"],
}


def test_definitions_json_and_human(console, use_client, capsys) -> None:  # noqa: F811
    use_client(FakeClient(retention_timeline_definitions=DEFS_RESP))

    assert cli.main(["retention-timeline", "definitions", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == "retention_timeline.v1"

    assert cli.main(["retention-timeline", "definitions"]) == 0
    assert "retention_timeline.v1" in _out(console)


def test_format_specs_list_show_set_delete(console, use_client, capsys) -> None:  # noqa: F811
    fake = use_client(
        FakeClient(
            list_retention_format_specs={
                "count": 1,
                "format_specs": [SPEC_ITEM],
                "spec_version": "retention_format_spec.v1",
            },
            get_retention_format_spec=SPEC_ITEM,
            upsert_retention_format_spec=SPEC_ITEM,
            delete_retention_format_spec=None,
        )
    )

    assert cli.main(["retention-timeline", "format-specs", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["count"] == 1

    assert cli.main(["retention-timeline", "format-specs", "show", "short", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["hook_window_s"] == 3.0

    assert (
        cli.main(
            [
                "retention-timeline",
                "format-specs",
                "set",
                "short",
                "--hook-window-s",
                "3.0",
                "--opening-window-s",
                "10.0",
                "--description",
                "Shorts 3s hook",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["format_key"] == "short"
    _, args, _ = fake.calls[-1]
    assert args == ("short", {"hook_window_s": 3.0, "opening_segment_window_s": 10.0, "description": "Shorts 3s hook"})

    # Delete refuses without --yes (non-interactive usage error).
    assert cli.main(["retention-timeline", "format-specs", "delete", "short", "--json"]) == cli_output.EXIT_USAGE
    capsys.readouterr()

    assert cli.main(["retention-timeline", "format-specs", "delete", "short", "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"deleted": True, "format_key": "short"}


def test_map_from_files_and_unavailable_flag(use_client, tmp_path: Path, capsys) -> None:  # noqa: F811
    fake = use_client(FakeClient(map_retention_timeline=SNAPSHOT))

    spec_file = tmp_path / "spec.json"
    spec_file.write_text(json.dumps({"format_key": "short", "hook_window_s": 3.0}), encoding="utf-8")
    events_file = tmp_path / "events.json"
    events_file.write_text(
        json.dumps([{"event_id": "scene_0", "start_ms": 0, "end_ms": 3_000}]),
        encoding="utf-8",
    )
    ret_file = tmp_path / "ret.json"
    ret_file.write_text(json.dumps([{"time_ms": 0, "audience_watch_ratio": 1.0}]), encoding="utf-8")

    rc = cli.main(
        [
            "retention-timeline",
            "map",
            "--external-video-id",
            "yt_short_01",
            "--format-spec-file",
            str(spec_file),
            "--events-file",
            str(events_file),
            "--retention-file",
            str(ret_file),
            "--duration-ms",
            "30000",
            "--retrieved-at",
            "2026-12-13T18:00:00+00:00",
            "--json",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["snapshot_id"] == SNAP_ID
    method, args, _ = fake.calls[-1]
    assert method == "map_retention_timeline"
    assert args[0]["video_duration_ms"] == 30_000
    assert args[0]["format_spec"]["hook_window_s"] == 3.0

    # Explicit unavailable flag sends retention_curve: None.
    rc2 = cli.main(
        [
            "retention-timeline",
            "map",
            "--record-id",
            REC_ID,
            "--format-key",
            "short",
            "--retention-unavailable",
            "--json",
        ]
    )
    assert rc2 == 0
    capsys.readouterr()
    assert fake.calls[-1][1][0]["retention_curve"] is None


def test_list_show_job_delete_and_error_exit_codes(console, use_client, capsys) -> None:  # noqa: F811
    use_client(
        FakeClient(
            list_retention_timeline_snapshots={
                "count": 1,
                "snapshots": [SNAPSHOT],
                "schema_version": "retention_timeline.v1",
                "metric_definitions": DEFS_RESP["metric_definitions"],
            },
            get_retention_timeline_snapshot=SNAPSHOT,
            get_job_retention_timeline={
                "job_id": JOB_ID,
                "count": 1,
                "snapshots": [SNAPSHOT],
                "schema_version": "retention_timeline.v1",
                "metric_definitions": DEFS_RESP["metric_definitions"],
            },
            delete_retention_timeline_snapshot=None,
        )
    )

    assert cli.main(["retention-timeline", "list", "--format-key", "short", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["count"] == 1

    assert cli.main(["retention-timeline", "show", SNAP_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["snapshot_id"] == SNAP_ID

    assert cli.main(["retention-timeline", "show", SNAP_ID]) == 0
    assert "scene_0" in _out(console)
    capsys.readouterr()

    assert cli.main(["retention-timeline", "job", JOB_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["job_id"] == JOB_ID

    assert cli.main(["retention-timeline", "delete", SNAP_ID, "--json"]) == cli_output.EXIT_USAGE
    capsys.readouterr()

    assert cli.main(["retention-timeline", "delete", SNAP_ID, "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"deleted": True, "snapshot_id": SNAP_ID}

    # 404 returns EXIT_NOT_FOUND (4).
    use_client(FakeClient(get_retention_timeline_snapshot=ClientError("not found", status=404)))
    assert cli.main(["retention-timeline", "show", SNAP_ID, "--json"]) == cli_output.EXIT_NOT_FOUND
    err_body = json.loads(capsys.readouterr().err)
    assert err_body["status"] == 404
