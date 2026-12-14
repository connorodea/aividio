"""Postgres-backed REST, GraphQL, and conversational agent integration tests for VS-15-011
(Retention at timeline events: per-format hook windows, deterministic mapping, duration rejection,
unavailable-never-zero persistence, retrieval time & metric definitions, and strict 404 tenant isolation).

All tests use offline fixtures and make zero live API calls.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

import video_studio.api  # noqa: F401
from video_studio import youtube_analytics as yta
from video_studio.agent import tools as agent_tools
from video_studio.config import get_settings
from video_studio.db import (
    ChannelProfile,
    Job,
    JobStatus,
    Publication,
    PublicationState,
    RetentionTimelinePointRow,
    RetentionTimelineSnapshotRow,
    session_scope,
)
from video_studio.intel import format_spec as intel_fs
from video_studio.intel.providers import ReferenceVideo
from video_studio.storage import job_dir
from video_studio.timeline import Asset, Provenance, Timeline, VisualClip

pytestmark = pytest.mark.db

RETRIEVED_AT = datetime(2026, 12, 13, 18, 0, 0, tzinfo=UTC)


def _seed_published_video_with_timeline(
    tenant_id: uuid.UUID,
    *,
    with_retention: bool = True,
    with_director_shots: bool = False,
    external_video_id: str | None = None,
) -> dict[str, uuid.UUID | str]:
    settings = get_settings()
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    ext_id = external_video_id or f"yt_vid_{uuid.uuid4().hex[:8]}"

    with session_scope() as db:
        ch = ChannelProfile(
            tenant_id=tenant_id,
            slug=f"rt-{uuid.uuid4().hex[:8]}",
            name="Retention Channel",
            youtube_channel_id="UC_RT_123456789012345678",
            created_at=now,
            updated_at=now,
        )
        db.add(ch)
        db.flush()

        job = Job(
            tenant_id=tenant_id,
            topic="Retention mapped fixture video",
            status=JobStatus.SUCCEEDED,
            result={"width": 1080, "height": 1920, "duration_ms": 30_000},
            created_at=now,
            finished_at=now,
        )
        db.add(job)
        db.flush()

        pub = Publication(
            tenant_id=tenant_id,
            channel_profile_id=ch.id,
            platform="youtube",
            job_id=job.id,
            state=PublicationState.PUBLISHED,
            artifact_path="/data/out.mp4",
            artifact_sha256="c" * 64,
            meta={"title": "Fixture Short", "kind": "short"},
            external_video_id=ext_id,
            created_at=now,
            updated_at=now,
        )
        db.add(pub)
        db.flush()

        curve = (
            (
                yta.RetentionPoint(0.0, 1.0, 0.72),
                yta.RetentionPoint(0.05, 0.92, 0.70),
                yta.RetentionPoint(0.10, 0.85, 0.66),
                yta.RetentionPoint(0.25, 0.71, 0.61),
                yta.RetentionPoint(0.50, 0.56, 0.55),
                yta.RetentionPoint(1.0, 0.34, 0.44),
            )
            if with_retention
            else None
        )
        rec = yta.upsert_db_record(
            db,
            yta.VideoAnalyticsRecord(
                record_id=str(uuid.uuid4()),
                tenant_id=tenant_id,
                external_video_id=ext_id,
                publication_id=pub.id,
                job_id=job.id,
                channel_profile_id=ch.id,
                video_format="short",
                period_start=date(2026, 11, 1),
                period_end=date(2026, 11, 28),
                retrieved_at=RETRIEVED_AT,
                views=5000,
                watch_time_minutes=190.0,
                avg_view_duration_seconds=22.8,
                avg_view_percentage=76.0,
                subscribers_gained=30,
                subscribers_lost=2,
                retention_curve=curve,
            ),
        )
        job_id = job.id
        pub_id = pub.id
        rec_id = uuid.UUID(rec.record_id)

    # Write canonical timeline.json (and optional director shots) inside the tenant's job_dir.
    jdir = job_dir(settings.data_dir, tenant_id, job_id)
    jdir.mkdir(parents=True, exist_ok=True)
    prov = Provenance(source="fixture", license="public-domain")
    tl = Timeline(
        duration_ms=30_000,
        assets=[
            Asset(id="a0", kind="image", path="assets/a0.png", sha256="a" * 64, provenance=prov),
            Asset(id="a1", kind="image", path="assets/a1.png", sha256="b" * 64, provenance=prov),
            Asset(id="a2", kind="image", path="assets/a2.png", sha256="c" * 64, provenance=prov),
        ],
        items=[
            VisualClip(asset_id="a0", start_ms=0, duration_ms=3_000),
            VisualClip(asset_id="a1", start_ms=3_000, duration_ms=7_000),
            VisualClip(asset_id="a2", start_ms=10_000, duration_ms=20_000),
        ],
    )
    (jdir / "timeline.json").write_text(tl.model_dump_json(indent=2), encoding="utf-8")

    if with_director_shots:
        ddir = jdir / "director"
        ddir.mkdir(parents=True, exist_ok=True)
        timing_payload = {
            "shots": [
                {"shot": "s1", "beat": "b1", "start_ms": 0, "duration_ms": 3_000},
                {"shot": "s2", "beat": "b2", "start_ms": 3_000, "duration_ms": 12_000},
                {"shot": "s3", "beat": "b3", "start_ms": 15_000, "duration_ms": 15_000},
            ]
        }
        (ddir / "09_timing.json").write_text(json.dumps(timing_payload), encoding="utf-8")

    return {"job_id": job_id, "publication_id": pub_id, "record_id": rec_id, "external_video_id": ext_id}


def test_format_spec_crud_and_map_from_vs12007_record_and_job_timeline(client, make_tenant) -> None:
    tenant_a, auth_a = make_tenant(f"rt-a-{uuid.uuid4().hex[:8]}")
    seeded = _seed_published_video_with_timeline(tenant_a, with_retention=True, with_director_shots=False)

    # Definitions route.
    defs = client.get("/v1/analytics/retention/definitions", headers=auth_a)
    assert defs.status_code == 200
    assert defs.json()["schema_version"] == "retention_timeline.v1"
    assert "hook_retention" in defs.json()["metric_definitions"]

    # Configure per-format specs for short (3.0s hook) and long_form (15.0s hook).
    put_short = client.put(
        "/v1/analytics/retention/format-specs/short",
        headers=auth_a,
        json={"hook_window_s": 3.0, "opening_segment_window_s": 10.0, "description": "Shorts 3s hook"},
    )
    assert put_short.status_code == 200, put_short.text
    assert put_short.json()["hook_window_s"] == 3.0

    put_long = client.put(
        "/v1/analytics/retention/format-specs/long_form",
        headers=auth_a,
        json={"hook_window_s": 15.0, "opening_segment_window_s": 30.0, "description": "Long-form 15s hook"},
    )
    assert put_long.status_code == 200, put_long.text

    listed_specs = client.get("/v1/analytics/retention/format-specs", headers=auth_a)
    assert listed_specs.status_code == 200
    assert listed_specs.json()["count"] == 2

    # Map authorized VS-12-007 retention record onto the job's timeline.json using saved `short` format spec.
    mapped = client.post(
        "/v1/analytics/retention/timeline/map",
        headers=auth_a,
        json={"youtube_analytics_record_id": str(seeded["record_id"]), "format_key": "short"},
    )
    assert mapped.status_code == 200, mapped.text
    body = mapped.json()
    assert body["retention_status"] == "available"
    assert body["retention_available"] is True
    assert body["point_count"] == 6
    assert body["configured_hook_window_s"] == 3.0
    assert body["opening_segment_window_s"] == 10.0
    assert body["hook_retention_ratio"] == pytest.approx(0.85)
    assert body["retrieved_at"] == RETRIEVED_AT.isoformat()
    assert "audience_watch_ratio" in body["metric_definitions"]

    # Verify deterministic timeline event mapping on each stored point.
    pts = {p["time_ms"]: p["timeline_event_id"] for p in body["mapped_points"]}
    assert pts == {
        0: "scene_0",
        1_500: "scene_0",
        3_000: "scene_1",
        7_500: "scene_1",
        15_000: "scene_2",
        30_000: "scene_2",
    }

    # Verify normalized SQL point rows were persisted with retrieval time and metric definition.
    snap_uuid = uuid.UUID(body["snapshot_id"])
    with session_scope() as db:
        rows = (
            db.execute(
                select(RetentionTimelinePointRow)
                .where(
                    RetentionTimelinePointRow.snapshot_id == snap_uuid,
                    RetentionTimelinePointRow.tenant_id == tenant_a,
                )
                .order_by(RetentionTimelinePointRow.point_index.asc())
            )
            .scalars()
            .all()
        )
        assert len(rows) == 6
        assert rows[0].timeline_event_id == "scene_0"
        assert rows[0].timeline_event_kind == "scene"
        assert rows[0].in_hook_window is True
        assert rows[0].retrieved_at.astimezone(UTC) == RETRIEVED_AT
        assert rows[0].metric_definition["name"] == "audience_watch_ratio"

    # Idempotent re-map of same (youtube_analytics_record_id, format_key) preserves snapshot_id.
    remapped = client.post(
        "/v1/analytics/retention/timeline/map",
        headers=auth_a,
        json={"youtube_analytics_record_id": str(seeded["record_id"]), "format_key": "short"},
    )
    assert remapped.status_code == 200
    assert remapped.json()["snapshot_id"] == body["snapshot_id"]

    # Mapping the same record under `long_form` format spec uses its 15.0s hook window instead!
    mapped_long = client.post(
        "/v1/analytics/retention/timeline/map",
        headers=auth_a,
        json={"youtube_analytics_record_id": str(seeded["record_id"]), "format_key": "long_form"},
    )
    assert mapped_long.status_code == 200
    assert mapped_long.json()["snapshot_id"] != body["snapshot_id"]
    assert mapped_long.json()["configured_hook_window_s"] == 15.0
    assert mapped_long.json()["hook_retention_ratio"] == pytest.approx(0.56)

    # Job listing endpoint returns both snapshots.
    by_job = client.get(f"/v1/analytics/retention/timeline/jobs/{seeded['job_id']}", headers=auth_a)
    assert by_job.status_code == 200
    assert by_job.json()["count"] == 2

    # Show and delete snapshot + format spec.
    shown = client.get(f"/v1/analytics/retention/timeline/{body['snapshot_id']}", headers=auth_a)
    assert shown.status_code == 200
    assert shown.json()["point_count"] == 6

    assert client.delete(f"/v1/analytics/retention/timeline/{body['snapshot_id']}", headers=auth_a).status_code == 204
    assert client.get(f"/v1/analytics/retention/timeline/{body['snapshot_id']}", headers=auth_a).status_code == 404
    assert client.delete("/v1/analytics/retention/format-specs/long_form", headers=auth_a).status_code == 204
    assert client.get("/v1/analytics/retention/format-specs/long_form", headers=auth_a).status_code == 404


def test_director_shots_and_intel_format_spec_mapping(client, make_tenant) -> None:
    tenant_a, auth_a = make_tenant(f"rt-shot-{uuid.uuid4().hex[:8]}")
    seeded = _seed_published_video_with_timeline(tenant_a, with_retention=True, with_director_shots=True)

    # Save an intel format spec under tenant_a with a custom 4.5s hook window.
    ref = ReferenceVideo(
        video_id="AbCdEfGhIjK",
        source_url="https://youtu.be/AbCdEfGhIjK",
        title="Intel Format Ref",
        channel="Chan",
        duration_s=30.0,
        transcript=[{"start": 0.0, "duration": 3.0, "text": "Wait until you see this"}],
        scene_times=[0.0, 3.0, 15.0],
        frame_paths=[],
    )
    built_spec = intel_fs.build_format_spec(ref, options=intel_fs.FormatSpecOptions(hook_window_s=4.5))
    intel_fs.save_format_spec(get_settings().data_dir, tenant_a, "AbCdEfGhIjK", built_spec)

    resp = client.post(
        "/v1/analytics/retention/timeline/map",
        headers=auth_a,
        json={
            "youtube_analytics_record_id": str(seeded["record_id"]),
            "intel_format_spec_id": "AbCdEfGhIjK",
        },
    )
    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert out["configured_hook_window_s"] == pytest.approx(4.5)
    assert out["format_spec"]["source"] == "intel_format_spec"
    # Director shots (s1, s2, s3) should be used as event IDs!
    mapped_events = {p["time_ms"]: (p["timeline_event_id"], p["timeline_event_kind"]) for p in out["mapped_points"]}
    assert mapped_events[0] == ("s1", "shot")
    assert mapped_events[3_000] == ("s2", "shot")
    assert mapped_events[15_000] == ("s3", "shot")


def test_missing_retention_curve_stored_as_unavailable_never_zero_and_db_check(client, make_tenant) -> None:
    tenant_a, auth_a = make_tenant(f"rt-unavail-{uuid.uuid4().hex[:8]}")
    seeded = _seed_published_video_with_timeline(tenant_a, with_retention=False)

    resp = client.post(
        "/v1/analytics/retention/timeline/map",
        headers=auth_a,
        json={
            "youtube_analytics_record_id": str(seeded["record_id"]),
            "format_spec": {"format_key": "short", "hook_window_s": 3.0},
        },
    )
    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert out["retention_status"] == "unavailable"
    assert out["retention_available"] is False
    assert out["point_count"] == 0
    assert out["mapped_points"] == []
    assert out["hook_retention_ratio"] is None
    assert out["opening_segment_retention_ratio"] is None
    assert out["hook_summary"] is None
    assert out["opening_segment_summary"] is None
    assert out["retrieved_at"] == RETRIEVED_AT.isoformat()
    assert "audience_watch_ratio" in out["metric_definitions"]
    for ev in out["event_summaries"]:
        assert ev["retention_status"] == "unavailable"
        assert ev["mean_watch_ratio"] is None

    # Zero stored point rows in Postgres.
    snap_id = uuid.UUID(out["snapshot_id"])
    with session_scope() as db:
        pts = (
            db.execute(
                select(RetentionTimelinePointRow).where(
                    RetentionTimelinePointRow.snapshot_id == snap_id,
                    RetentionTimelinePointRow.tenant_id == tenant_a,
                )
            )
            .scalars()
            .all()
        )
        assert pts == []

    # DB-level CHECK constraint rejects storing unavailable with 0.0 hook retention ratio!
    with pytest.raises(IntegrityError):
        with session_scope() as db:
            db.add(
                RetentionTimelineSnapshotRow(
                    tenant_id=tenant_a,
                    external_video_id="bad_zero_fill",
                    format_key="short",
                    configured_hook_window_s=3.0,
                    effective_hook_window_s=3.0,
                    opening_segment_window_s=3.0,
                    video_duration_ms=30_000,
                    retention_status="unavailable",
                    source="test",
                    retrieved_at=RETRIEVED_AT,
                    point_count=0,
                    hook_retention_ratio=0.0,
                    opening_segment_retention_ratio=None,
                    format_spec={"format_key": "short", "hook_window_s": 3.0},
                    timeline_events=[],
                    mapped_points=[],
                    hook_summary=None,
                    opening_segment_summary=None,
                    event_summaries=[],
                    schema_version="retention_timeline.v1",
                    metric_definitions={},
                )
            )
            db.flush()


def test_negative_validation_points_beyond_duration_and_missing_format_spec(client, make_tenant) -> None:
    _, auth_a = make_tenant(f"rt-neg-{uuid.uuid4().hex[:8]}")

    # Points beyond video duration rejected with 422.
    resp_beyond = client.post(
        "/v1/analytics/retention/timeline/map",
        headers=auth_a,
        json={
            "external_video_id": "vid_over",
            "format_spec": {"format_key": "short", "hook_window_s": 3.0},
            "video_duration_ms": 10_000,
            "timeline_events": [{"event_id": "scene_0", "start_ms": 0, "end_ms": 10_000}],
            "retention_curve": [
                {"time_ms": 2_000, "audience_watch_ratio": 0.9},
                {"time_ms": 10_500, "audience_watch_ratio": 0.4},
            ],
            "retrieved_at": RETRIEVED_AT.isoformat(),
        },
    )
    assert resp_beyond.status_code == 422
    assert "exceeds video duration" in resp_beyond.text

    # Missing format spec (no constant fallback) rejected with 422.
    resp_no_spec = client.post(
        "/v1/analytics/retention/timeline/map",
        headers=auth_a,
        json={
            "external_video_id": "vid_nospec",
            "video_duration_ms": 10_000,
            "timeline_events": [{"event_id": "scene_0", "start_ms": 0, "end_ms": 10_000}],
            "retention_curve": [{"time_ms": 2_000, "audience_watch_ratio": 0.9}],
            "retrieved_at": RETRIEVED_AT.isoformat(),
        },
    )
    assert resp_no_spec.status_code == 422


def test_strict_tenant_isolation_returns_404(client, make_tenant) -> None:
    tenant_a, auth_a = make_tenant(f"rt-iso-a-{uuid.uuid4().hex[:8]}")
    _, auth_b = make_tenant(f"rt-iso-b-{uuid.uuid4().hex[:8]}")
    seeded_a = _seed_published_video_with_timeline(tenant_a, with_retention=True)

    # Tenant A creates format spec + intel spec + mapped snapshot.
    assert (
        client.put(
            "/v1/analytics/retention/format-specs/short",
            headers=auth_a,
            json={"hook_window_s": 3.0},
        ).status_code
        == 200
    )
    intel_fs.save_format_spec(
        get_settings().data_dir,
        tenant_a,
        "TenantASpec1",
        {"video_id": "TenantASpec1", "hook": {"window_s": [0.0, 4.0]}},
    )
    snap_resp = client.post(
        "/v1/analytics/retention/timeline/map",
        headers=auth_a,
        json={"youtube_analytics_record_id": str(seeded_a["record_id"]), "format_key": "short"},
    )
    assert snap_resp.status_code == 200
    snap_id = snap_resp.json()["snapshot_id"]

    # Tenant B gets strict 404 on every cross-tenant resource and empty lists.
    assert client.get("/v1/analytics/retention/format-specs/short", headers=auth_b).status_code == 404
    assert client.delete("/v1/analytics/retention/format-specs/short", headers=auth_b).status_code == 404
    assert client.get(f"/v1/analytics/retention/timeline/{snap_id}", headers=auth_b).status_code == 404
    assert client.delete(f"/v1/analytics/retention/timeline/{snap_id}", headers=auth_b).status_code == 404
    assert client.get(f"/v1/analytics/retention/timeline/jobs/{seeded_a['job_id']}", headers=auth_b).status_code == 404

    assert (
        client.post(
            "/v1/analytics/retention/timeline/map",
            headers=auth_b,
            json={
                "youtube_analytics_record_id": str(seeded_a["record_id"]),
                "format_spec": {"format_key": "short", "hook_window_s": 3.0},
            },
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/v1/analytics/retention/timeline/map",
            headers=auth_b,
            json={
                "job_id": str(seeded_a["job_id"]),
                "external_video_id": "other",
                "format_spec": {"format_key": "short", "hook_window_s": 3.0},
            },
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/v1/analytics/retention/timeline/map",
            headers=auth_b,
            json={
                "external_video_id": "other",
                "intel_format_spec_id": "TenantASpec1",
                "video_duration_ms": 10_000,
                "timeline_events": [{"event_id": "scene_0", "start_ms": 0, "end_ms": 10_000}],
            },
        ).status_code
        == 404
    )

    list_b = client.get("/v1/analytics/retention/timeline", headers=auth_b)
    assert list_b.status_code == 200
    assert list_b.json()["count"] == 0
    assert snap_id not in list_b.text


def test_graphql_and_agent_tools_parity(client, make_tenant) -> None:
    tenant_a, auth_a = make_tenant(f"rt-gql-a-{uuid.uuid4().hex[:8]}")
    tenant_b, auth_b = make_tenant(f"rt-gql-b-{uuid.uuid4().hex[:8]}")
    seeded_a = _seed_published_video_with_timeline(tenant_a, with_retention=True)

    def gql(query: str, variables: dict | None = None, headers: dict = auth_a) -> dict:
        r = client.post("/v1/graphql", headers=headers, json={"query": query, "variables": variables or {}})
        assert r.status_code == 200, r.text
        return r.json()

    # Upsert format spec via GraphQL mutation.
    res_spec = gql(
        """
        mutation($key: String!, $hook: Float!, $open: Float) {
          upsertRetentionFormatSpec(formatKey: $key, hookWindowS: $hook, openingSegmentWindowS: $open) {
            formatKey hookWindowS openingSegmentWindowS
          }
        }
        """,
        {"key": "short", "hook": 3.0, "open": 10.0},
    )
    assert "errors" not in res_spec
    assert res_spec["data"]["upsertRetentionFormatSpec"]["hookWindowS"] == 3.0

    # Map retention timeline via GraphQL mutation.
    res_map = gql(
        """
        mutation($input: JSON!) {
          mapRetentionTimeline(input: $input) {
            snapshotId retentionStatus retentionAvailable pointCount
            configuredHookWindowS hookRetentionRatio openingSegmentRetentionRatio
            mappedPoints { timeMs timelineEventId timelineEventKind inHookWindow }
          }
        }
        """,
        {"input": {"youtube_analytics_record_id": str(seeded_a["record_id"]), "format_key": "short"}},
    )
    assert "errors" not in res_map, res_map
    snap = res_map["data"]["mapRetentionTimeline"]
    assert snap["retentionStatus"] == "available"
    assert snap["pointCount"] == 6
    assert snap["hookRetentionRatio"] == pytest.approx(0.85)
    snap_id = snap["snapshotId"]

    # Query snapshot + job snapshots + definitions via GraphQL.
    res_q = gql(
        """
        query($sid: UUID!, $jid: UUID!) {
          retentionTimelineDefinitions { schemaVersion }
          retentionTimelineSnapshot(snapshotId: $sid) { snapshotId retentionStatus pointCount }
          retentionTimelineJobSnapshots(jobId: $jid) { jobId count }
        }
        """,
        {"sid": snap_id, "jid": str(seeded_a["job_id"])},
    )
    assert "errors" not in res_q, res_q
    assert res_q["data"]["retentionTimelineDefinitions"]["schemaVersion"] == "retention_timeline.v1"
    assert res_q["data"]["retentionTimelineSnapshot"]["snapshotId"] == snap_id
    assert res_q["data"]["retentionTimelineJobSnapshots"]["count"] == 1

    # Cross-tenant GraphQL read fails with NOT_FOUND / 404.
    res_b = gql(
        "query($sid: UUID!) { retentionTimelineSnapshot(snapshotId: $sid) { snapshotId } }",
        {"sid": snap_id},
        headers=auth_b,
    )
    assert res_b.get("errors")
    assert res_b["errors"][0]["extensions"]["status"] == 404

    # Conversational agent read-only tools execute cleanly for tenant A and 404 for tenant B.
    by_name = {t.name: t for t in agent_tools.TOOLS}
    for name in (
        "list_retention_format_specs",
        "get_retention_format_spec",
        "list_retention_timeline_snapshots",
        "get_retention_timeline_snapshot",
        "get_job_retention_timeline",
        "get_retention_timeline_definitions",
    ):
        assert name in by_name

    def _call_tool(tool: agent_tools.Tool, ctx: agent_tools.Context, raw_args: dict) -> dict:
        return tool.handler(ctx, tool.params.model_validate(raw_args))

    with session_scope() as db:
        ctx_a = agent_tools.Context(tenant_id=tenant_a, db=db, run_id=uuid.uuid4(), tool_use_id="tu_a")
        ctx_b = agent_tools.Context(tenant_id=tenant_b, db=db, run_id=uuid.uuid4(), tool_use_id="tu_b")
        assert (
            _call_tool(by_name["get_retention_timeline_definitions"], ctx_a, {})["schema_version"]
            == "retention_timeline.v1"
        )
        assert _call_tool(by_name["list_retention_format_specs"], ctx_a, {})["count"] == 1
        assert _call_tool(by_name["get_retention_format_spec"], ctx_a, {"format_key": "short"})["hook_window_s"] == 3.0
        assert _call_tool(by_name["list_retention_timeline_snapshots"], ctx_a, {})["count"] == 1
        assert (
            _call_tool(by_name["get_retention_timeline_snapshot"], ctx_a, {"snapshot_id": snap_id})["snapshot_id"]
            == snap_id
        )
        assert (
            _call_tool(by_name["get_job_retention_timeline"], ctx_a, {"job_id": str(seeded_a["job_id"])})["count"] == 1
        )

        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc_info:
            _call_tool(by_name["get_retention_timeline_snapshot"], ctx_b, {"snapshot_id": snap_id})
        assert exc_info.value.status_code == 404
