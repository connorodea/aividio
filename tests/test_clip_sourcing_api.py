"""Postgres-backed API integration tests for clip sourcing, guardrails, takedowns, plans, and 404 tenant isolation."""

from __future__ import annotations

import shutil
import subprocess
import uuid
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from video_studio import clip_sourcing as cs
from video_studio.config import get_settings
from video_studio.db import ChannelProfile, Job, Publication, ResearchSource, session_scope, utcnow
from video_studio.intel.trends import TopicSource, TopicSuggestion, TrendReport, save_trend_report
from video_studio.providers import netguard

pytestmark = pytest.mark.db


def _make_fixture_video(path: Path, duration_s: float = 16.0) -> Path:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg not installed")
    proc = subprocess.run(
        [
            ffmpeg,
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=c=0x112233:s=640x360:r=30:d={duration_s}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=300:sample_rate=44100:duration={duration_s}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(path),
        ],
        check=False,
        capture_output=True,
    )
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    return path


def _patch_fake_downloader(monkeypatch: pytest.MonkeyPatch, fixture_mp4: Path) -> None:
    """Mock network & yt-dlp by trimming from a local fixture MP4 (zero live downloads)."""
    monkeypatch.setattr(netguard, "require_public_https", lambda url: None)

    def fake_yt_dlp(url: str, out_dir: Path, *, segment_in_ms: int, segment_out_ms: int, **kwargs):
        dest = out_dir / "segment.mp4"
        cs._trim_local_video_segment(
            fixture_mp4,
            dest,
            segment_in_ms=segment_in_ms,
            segment_out_ms=segment_out_ms,
        )
        return dest, {"title": "Mocked Event Footage", "channel": "CivicPressTV", "duration": 120.0}

    monkeypatch.setattr(cs, "_download_with_yt_dlp", fake_yt_dlp)


def test_clip_sourcing_api_search_fetch_policy_audit_takedown_and_tenant_isolation(
    client, make_tenant, monkeypatch, tmp_path
):
    fixture_mp4 = _make_fixture_video(tmp_path / "event.mp4", duration_s=16.0)
    _patch_fake_downloader(monkeypatch, fixture_mp4)

    tenant_a, auth_a = make_tenant("clip-src-a")
    _, auth_b = make_tenant("clip-src-b")

    # 1. Search with mocked transport
    def mock_search_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "images-api.nasa.gov":
            return httpx.Response(
                200,
                json={
                    "collection": {
                        "items": [
                            {
                                "href": "https://images-assets.nasa.gov/video/DEMO/DEMO~orig.mp4",
                                "data": [
                                    {
                                        "nasa_id": "DEMO",
                                        "title": "Orbital Rocket Launch",
                                        "center": "KSC",
                                        "date_created": "2026-12-12T00:00:00Z",
                                    }
                                ],
                            }
                        ]
                    }
                },
            )
        return httpx.Response(200, json={})

    orig_http_client = cs._http_client
    monkeypatch.setattr(
        cs,
        "_http_client",
        lambda transport=None, timeout_s=12.0: orig_http_client(
            transport=httpx.MockTransport(mock_search_handler), timeout_s=timeout_s
        ),
    )

    s_resp = client.post(
        "/v1/clips/sources/search",
        json={"query": "Orbital Rocket Launch", "sources": ["public_domain"], "limit": 5},
        headers=auth_a,
    )
    assert s_resp.status_code == 200, s_resp.text
    s_data = s_resp.json()
    assert s_data["total"] == 1
    assert s_data["candidates"][0]["license_detected"] == "public_domain"
    assert s_data["candidates"][0]["use_mode"] == "licensed"

    # 2. Fetch bounded 3s unlicensed clip -> classified as fair_use_excerpt, registered in media library + Upload
    f_resp = client.post(
        "/v1/clips/sources/fetch",
        json={
            "source_url": "https://www.youtube.com/watch?v=event001",
            "segment_in_ms": 1000,
            "segment_out_ms": 4000,
            "platform": "youtube",
            "channel_owner": "CivicPressTV",
            "title": "City Hall Briefing",
            "license_detected": "standard",
            "source_duration_ms": 120_000,
            "has_real_person": True,
        },
        headers=auth_a,
    )
    assert f_resp.status_code == 201, f_resp.text
    clip = f_resp.json()
    clip_id = clip["id"]
    upload_id = clip["upload_id"]
    assert clip["use_mode"] == "fair_use_excerpt"
    assert clip["channel_owner"] == "CivicPressTV"
    assert upload_id is not None and len(clip["sha256"]) == 64

    # List & Get for tenant A; strict 404 for tenant B
    assert client.get("/v1/clips/sources", headers=auth_a).json()["total"] == 1
    assert client.get("/v1/clips/sources", headers=auth_b).json()["total"] == 0
    assert client.get(f"/v1/clips/sources/{clip_id}", headers=auth_a).status_code == 200
    assert client.get(f"/v1/clips/sources/{clip_id}", headers=auth_b).status_code == 404

    # 3. Validate RenderSpec v1 via BOTH /v1/clips/validate and /v1/renders/validate
    # Non-compliant RenderSpec (missing narration + missing attribution + 100% unlicensed > 30%)
    bad_spec = {
        "schema_version": "1",
        "tracks": [
            {
                "id": "v1",
                "kind": "video",
                "clips": [{"kind": "video", "upload_id": upload_id, "start_ms": 0, "in_ms": 0, "duration_ms": 3000}],
            }
        ],
    }
    val_bad = client.post("/v1/renders/validate", json=bad_spec, headers=auth_a)
    assert val_bad.status_code == 200, val_bad.text
    bad_out = val_bad.json()
    assert bad_out["valid"] is False
    bad_codes = {e["code"] for e in bad_out["errors"]}
    assert {
        "fair_use_commentary_required",
        "fair_use_attribution_required",
        "fair_use_max_unlicensed_ratio",
    } <= bad_codes
    # Every error names the rule and policy setting
    for err in bad_out["errors"]:
        assert "rule=" in err["message"] and "setting=" in err["message"]

    # Compliant RenderSpec: 12s total (3s clip = 25% <= 30%), narration tone + attribution text overlay
    good_spec = {
        "schema_version": "1",
        "duration_ms": 12000,
        "tracks": [
            {
                "id": "v1",
                "kind": "video",
                "clips": [
                    {"kind": "image", "solid_color": "#112233", "start_ms": 0, "duration_ms": 4000},
                    {"kind": "video", "upload_id": upload_id, "start_ms": 4000, "in_ms": 0, "duration_ms": 3000},
                    {"kind": "image", "solid_color": "#112233", "start_ms": 7000, "duration_ms": 5000},
                ],
            },
            {
                "id": "a1",
                "kind": "audio",
                "clips": [{"kind": "audio", "tone_hz": 220.0, "start_ms": 0, "duration_ms": 12000}],
            },
            {
                "id": "t1",
                "kind": "text",
                "clips": [
                    {
                        "kind": "text",
                        "text": "Source: CivicPressTV / Youtube",
                        "start_ms": 4000,
                        "duration_ms": 3000,
                    }
                ],
            },
        ],
    }
    val_good = client.post("/v1/renders/validate", json=good_spec, headers=auth_a)
    assert val_good.status_code == 200, val_good.text
    assert val_good.json()["valid"] is True, val_good.json()

    # 4. Tenant policy update & immutable audit trail
    p0 = client.get("/v1/clips/policy", headers=auth_a).json()
    assert p0["policy"]["max_excerpt_seconds"] == 10.0
    assert p0["policy"]["max_unlicensed_ratio"] == 0.30

    p1 = client.put(
        "/v1/clips/policy",
        json={"max_excerpt_seconds": 6.0, "max_unlicensed_ratio": 0.25, "reason": "Newsroom editorial cap"},
        headers=auth_a,
    )
    assert p1.status_code == 200, p1.text
    assert p1.json()["policy"]["max_excerpt_seconds"] == 6.0
    assert p1.json()["audit"]["before"]["max_excerpt_seconds"] == 10.0
    assert p1.json()["audit"]["after"]["max_excerpt_seconds"] == 6.0
    assert p1.json()["audit"]["reason"] == "Newsroom editorial cap"

    audits = client.get("/v1/clips/policy/audit", headers=auth_a).json()
    assert audits["total"] == 1
    # Tenant B's policy is isolated and untouched
    assert client.get("/v1/clips/policy", headers=auth_b).json()["policy"]["max_excerpt_seconds"] == 10.0
    assert client.get("/v1/clips/policy/audit", headers=auth_b).json()["total"] == 0

    # 5. Create a Job & Publication referencing the clip, then run Takedown
    tenant_a_uuid = uuid.UUID(tenant_a)
    with session_scope() as db:
        job = Job(
            tenant_id=tenant_a_uuid,
            topic="Briefing Commentary",
            template="bold",
            options={"sourced_clip_ids": [clip_id]},
        )
        db.add(job)
        db.flush()
        ch = ChannelProfile(tenant_id=tenant_a_uuid, slug="news-ch", name="News Channel")
        db.add(ch)
        db.flush()
        pub = Publication(
            tenant_id=tenant_a_uuid,
            channel_profile_id=ch.id,
            platform="youtube",
            job_id=job.id,
            artifact_path="output.mp4",
            artifact_sha256="b" * 64,
            meta={"title": "Published Briefing"},
        )
        db.add(pub)
        db.flush()
        job_id_str = str(job.id)
        pub_id_str = str(pub.id)

    # Tenant B cannot take down Tenant A's clip -> 404
    assert (
        client.post(
            "/v1/clips/sources/takedown",
            json={"clip_id": clip_id, "reason": "Cross tenant attempt"},
            headers=auth_b,
        ).status_code
        == 404
    )

    # Tenant A records takedown
    td_resp = client.post(
        "/v1/clips/sources/takedown",
        json={"clip_id": clip_id, "reason": "Rights holder takedown request", "claimant": "CivicPressTV Legal"},
        headers=auth_a,
    )
    assert td_resp.status_code == 201, td_resp.text
    td = td_resp.json()
    assert clip_id in td["removed_clip_ids"]
    assert job_id_str in td["flagged_job_ids"]
    assert pub_id_str in td["flagged_publication_ids"]

    # RenderSpec referencing taken-down clip is now REJECTED!
    val_after_td = client.post("/v1/renders/validate", json=good_spec, headers=auth_a).json()
    assert val_after_td["valid"] is False
    assert "source_taken_down" in {e["code"] for e in val_after_td["errors"]}

    # Future fetch of the taken-down URL is BLOCKED (403)
    blocked_fetch = client.post(
        "/v1/clips/sources/fetch",
        json={
            "source_url": "https://www.youtube.com/watch?v=event001",
            "segment_in_ms": 0,
            "segment_out_ms": 3000,
        },
        headers=auth_a,
    )
    assert blocked_fetch.status_code == 403

    # Blocked sources list & cross-tenant 404 delete
    blocks = client.get("/v1/clips/blocked-sources", headers=auth_a).json()
    assert blocks["total"] >= 1
    block_id = blocks["blocked_sources"][0]["id"]
    assert client.delete(f"/v1/clips/blocked-sources/{block_id}", headers=auth_b).status_code == 404
    assert client.delete(f"/v1/clips/blocked-sources/{block_id}", headers=auth_a).status_code == 200


def test_agent_flow_and_realtime_trend_trigger_with_human_approval_gate(client, make_tenant, monkeypatch, tmp_path):
    fixture_mp4 = _make_fixture_video(tmp_path / "breaking.mp4", duration_s=16.0)
    _patch_fake_downloader(monkeypatch, fixture_mp4)

    tenant_a, auth_a = make_tenant("clip-plan-a")
    _, auth_b = make_tenant("clip-plan-b")

    # Seed a VS-12-005 ResearchSource row for Tenant A
    tenant_a_uuid = uuid.UUID(tenant_a)
    with session_scope() as db:
        db.add(
            ResearchSource(
                tenant_id=tenant_a_uuid,
                source_id="web:ai-summit-2026",
                kind="web_page",
                url="https://reuters.example.com/ai-summit",
                title="Global AI Safety Summit Opens",
                body="Leaders announced new transparency commitments for frontier video models.",
                content_sha256="c" * 64,
                fetched_at=utcnow(),
            )
        )

    # Fetch one sourced clip for Tenant A
    clip = client.post(
        "/v1/clips/sources/fetch",
        json={
            "source_url": "https://www.youtube.com/watch?v=summit99",
            "segment_in_ms": 0,
            "segment_out_ms": 4000,
            "channel_owner": "SummitBroadcast",
            "title": "Keynote Clip",
            "license_detected": "standard",
            "source_duration_ms": 300_000,
        },
        headers=auth_a,
    ).json()

    # 1. Standard agent flow: brief -> research -> storyboard draft -> awaiting_approval
    plan_resp = client.post(
        "/v1/clips/plans",
        json={
            "topic": "Global AI Safety Summit",
            "brief": "Explain the key policy commitments announced today with commentary.",
            "clip_ids": [clip["id"]],
            "research_source_ids": ["web:ai-summit-2026"],
            "target_duration_ms": 30_000,
        },
        headers=auth_a,
    )
    assert plan_resp.status_code == 201, plan_resp.text
    plan = plan_resp.json()
    plan_id = plan["id"]
    assert plan["status"] == "awaiting_approval"
    assert plan["research"]["source_count"] == 1
    assert plan["validation"]["valid"] is True
    # Storyboard draft carries clip_ref & on-screen attribution overlay
    clip_scenes = [s for s in plan["storyboard"]["scenes"] if s.get("sourced_clip_id") == clip["id"]]
    assert len(clip_scenes) == 1
    assert clip_scenes[0]["visual"]["clip_ref"]["channel_owner"] == "SummitBroadcast"
    assert any("SummitBroadcast" in ov["text"] for ov in clip_scenes[0]["overlays"])

    # Tenant isolation 404
    assert client.get(f"/v1/clips/plans/{plan_id}", headers=auth_b).status_code == 404

    # Human approval gate rejects stale/wrong content_hash (409)
    wrong = client.post(
        f"/v1/clips/plans/{plan_id}/approve",
        json={"content_hash": "0" * 64, "notes": "wrong hash"},
        headers=auth_a,
    )
    assert wrong.status_code == 409

    # Valid approval with queue_render=True creates a Job
    approved = client.post(
        f"/v1/clips/plans/{plan_id}/approve",
        json={"content_hash": plan["content_hash"], "notes": "Reviewed and approved", "queue_render": True},
        headers=auth_a,
    )
    assert approved.status_code == 200, approved.text
    app_data = approved.json()
    assert app_data["status"] == "rendered"
    assert app_data["render_job_id"] is not None

    # 2. Real-time mode: save a VS-09-008 TrendReport and trigger /v1/clips/plans/realtime
    trend_id = uuid.uuid4()
    report = TrendReport(
        id=trend_id,
        created_at=datetime.now(UTC),
        queries=("breaking tech",),
        generated_at=datetime.now(UTC).isoformat(),
        source_provider="offline",
        source_license="offline_fixture",
        quota_units_used=0,
        suggestions=(
            TopicSuggestion(
                topic="New Open-Weight Video Model Released",
                angle="Short-form breakout (4.5x median views)",
                score=92.5,
                source=TopicSource(
                    provider="offline",
                    license_type="offline_fixture",
                    query="breaking tech",
                    video_id="vid123",
                    video_url="https://www.youtube.com/watch?v=vid123",
                    title="New Open-Weight Video Model Released",
                    channel_id="ch1",
                    channel_title="AIWeekly",
                    published_at=datetime.now(UTC).isoformat(),
                    views=250_000,
                    duration_s=45.0,
                    is_short=True,
                    outlier_score=4.5,
                    views_per_sub=2.1,
                ),
            ),
        ),
    )
    save_trend_report(get_settings().data_dir, tenant_a_uuid, str(trend_id), report)

    # Cross-tenant trend report returns 404
    assert (
        client.post(
            "/v1/clips/plans/realtime",
            json={"trend_report_id": str(trend_id)},
            headers=auth_b,
        ).status_code
        == 404
    )

    rt_resp = client.post(
        "/v1/clips/plans/realtime",
        json={"trend_report_id": str(trend_id), "clip_ids": [clip["id"]]},
        headers=auth_a,
    )
    assert rt_resp.status_code == 201, rt_resp.text
    rt = rt_resp.json()
    assert rt["mode"] == "realtime"
    assert rt["trend_report_id"] == str(trend_id)
    assert rt["topic"] == "New Open-Weight Video Model Released"
    assert rt["status"] == "awaiting_approval"


def test_clip_sourcing_agent_tools_registered_and_safe():
    from video_studio.agent import tools as agent_tools

    names = {t.name for t in agent_tools.TOOLS}
    expected = {
        "clip_source_search",
        "clip_source_fetch",
        "clip_source_list",
        "clip_source_plan",
        "clip_source_realtime",
        "clip_source_takedown",
    }
    assert expected <= names
    forbidden = {"tenant_id", "api_key", "key", "url", "webhook_url", "command", "authorization"}
    for tool in agent_tools.TOOLS:
        if tool.name in expected:
            fields = set(tool.params.model_fields)
            assert not (fields & forbidden), f"{tool.name} exposes forbidden fields: {fields & forbidden}"
