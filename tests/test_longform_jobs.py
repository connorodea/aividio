"""Unit, real-media (ffprobe-verified multi-minute 16:9), resume, cancel, tenant isolation,
API, GraphQL, and MCP tests for VS-15-003 (Long-form 16:9 jobs: orientation and duration limits
per template and plan).
"""

from __future__ import annotations

import hashlib
import json
import math
import shutil
import struct
import uuid
import wave
from datetime import timedelta
from pathlib import Path
from typing import Any

import anyio
import pytest
from PIL import Image

from video_studio.channels import ChannelConfig
from video_studio.config import Settings
from video_studio.db import Job, JobStatus, Tenant, session_scope, utcnow
from video_studio.longform import (
    DECISION_DOC_REL,
    LONGFORM_TEMPLATES,
    LongformPlanRestrictionError,
    LongformValidationError,
    effective_max_duration_s,
    plan_allows_longform,
    plan_longform_policy,
    read_plan_decision_record,
    validate_template_and_plan_for_longform,
    validate_timeline_for_template_and_plan,
)
from video_studio.longform_pilot import (
    ChapterBrief,
    LongformCancelledError,
    LongformPilotBrief,
    build_longform_package,
)
from video_studio.quotas import PLANS, Plan
from video_studio.render import RenderCancelled, probe, render, verify_output
from video_studio.storage import job_dir
from video_studio.templates import TEMPLATES, Template
from video_studio.timeline import (
    LANDSCAPE_CANVAS,
    VERTICAL_CANVAS,
    Asset,
    AudioClip,
    Caption,
    CaptionStyle,
    Provenance,
    Timeline,
    VisualClip,
)
from video_studio.usage import plan_for
from video_studio.worker import task_time_limits


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_tone_wav(path: Path, duration_s: float, *, sample_rate: int = 22050, freq_hz: float = 440.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_samples = int(round(duration_s * sample_rate))
    # Build one 1-second period and repeat for speed on multi-minute fixtures
    period_n = sample_rate
    period_samples = [int(10000 * math.sin(2.0 * math.pi * freq_hz * i / sample_rate)) for i in range(period_n)]
    period_bytes = struct.pack(f"<{period_n}h", *period_samples)
    full_chunks, rem = divmod(n_samples, period_n)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        for _ in range(full_chunks):
            wf.writeframesraw(period_bytes)
        if rem:
            wf.writeframesraw(period_bytes[: rem * 2])
    return path


def _make_landscape_still(path: Path, rgb: tuple[int, int, int]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (640, 360), rgb)
    img.save(path, format="PNG")
    return path


def _build_multi_minute_16_9_timeline(asset_root: Path, *, duration_s: int = 126, scenes: int = 3) -> Timeline:
    """Create a real 16:9 1920x1080 multi-minute Timeline with procedural PNGs and WAV audio."""
    duration_ms = duration_s * 1000
    scene_ms = duration_ms // scenes
    wav_path = _write_tone_wav(asset_root / "audio" / "narration.wav", float(duration_s))
    assets: list[Asset] = [
        Asset(
            id="narration",
            kind="audio",
            path="audio/narration.wav",
            sha256=_sha256(wav_path),
            provenance=Provenance(source="synthetic", license="public-domain"),
        )
    ]
    items: list[Any] = [AudioClip(asset_id="narration", start_ms=0, duration_ms=duration_ms)]
    palette = [(28, 62, 110), (34, 96, 84), (112, 64, 38), (74, 48, 108)]
    cursor = 0
    for idx in range(scenes):
        img_rel = f"media/scene_{idx:02d}.png"
        img_path = _make_landscape_still(asset_root / img_rel, palette[idx % len(palette)])
        aid = f"visual_{idx:02d}"
        assets.append(
            Asset(
                id=aid,
                kind="image",
                path=img_rel,
                sha256=_sha256(img_path),
                provenance=Provenance(source="procedural", license="public-domain"),
            )
        )
        seg_ms = duration_ms - cursor if idx == scenes - 1 else scene_ms
        items.append(VisualClip(asset_id=aid, start_ms=cursor, duration_ms=seg_ms, motion="none"))
        items.append(
            Caption(
                text=f"Chapter {idx + 1}: Long-form 16:9 timeline verification",
                start_ms=cursor + 500,
                duration_ms=4000,
            )
        )
        cursor += seg_ms
    return Timeline(
        width=LANDSCAPE_CANVAS[0],
        height=LANDSCAPE_CANVAS[1],
        fps=30,
        duration_ms=duration_ms,
        assets=assets,
        items=items,
        caption_style=LONGFORM_TEMPLATES["landscape-explainer"].caption_style,
    )


# --- 1. Unit tests: orientation, template declarations, plan decision in docs/DECISIONS.md ---


def test_plan_decision_recorded_in_decisions_md() -> None:
    record = read_plan_decision_record()
    assert record is not None, f"VS-15-003 plan limit decision must be recorded in {DECISION_DOC_REL}"
    assert "max_video_seconds=60" in record
    assert "max_video_seconds=600" in record
    assert "max_video_seconds=1800" in record


def test_shorts_templates_unchanged_and_reject_16_9_and_long_durations() -> None:
    for tpl in TEMPLATES.values():
        assert tpl.canvas == VERTICAL_CANVAS
        assert tpl.orientation == "vertical"
        assert tpl.aspect_ratio == "9:16"
        assert tpl.allows_longform is False
        assert tpl.max_duration_s is None

    bold = TEMPLATES["bold"]
    pro = PLANS["pro"]

    with pytest.raises(LongformValidationError, match="16:9"):
        validate_template_and_plan_for_longform(bold, pro, requested_orientation="16:9")

    with pytest.raises(LongformValidationError, match="short-form limit"):
        validate_template_and_plan_for_longform(
            bold,
            pro,
            requested_orientation="9:16",
            requested_duration_s=240,
            require_longform_template=False,
        )

    # 9:16 shorts up to plan/shorts limit still validate cleanly when not requiring longform.
    ok_short = validate_template_and_plan_for_longform(
        bold,
        PLANS["free"],
        requested_orientation="9:16",
        requested_duration_s=45,
        require_longform_template=False,
    )
    assert ok_short.canvas == VERTICAL_CANVAS
    assert ok_short.aspect_ratio == "9:16"


def test_longform_policy_derives_dynamically_from_plan_and_settings_overrides() -> None:
    assert plan_allows_longform(PLANS["free"]) is False
    assert plan_allows_longform(PLANS["pro"]) is True
    assert plan_allows_longform(PLANS["business"]) is True

    # Operator override raises free plan's max_video_seconds dynamically without code edits.
    free_tenant = Tenant(name="free-override", plan="free")
    overridden = plan_for(free_tenant, Settings(max_video_seconds_free=360))
    assert overridden.max_video_seconds == 360
    assert plan_allows_longform(overridden) is True
    pol = plan_longform_policy(overridden)
    assert pol["longform_allowed"] is True
    assert pol["max_video_seconds"] == 360
    assert pol["decision_ref"] == DECISION_DOC_REL

    # Worker task time limits also scale with Settings overrides.
    soft_default, _ = task_time_limits(Settings())
    soft_long, hard_long = task_time_limits(Settings(max_video_seconds_business=3600))
    assert soft_long > soft_default
    assert hard_long == soft_long + 300


def test_timeline_validation_for_template_and_plan(tmp_path: Path) -> None:
    tl_16_9 = _build_multi_minute_16_9_timeline(tmp_path, duration_s=240, scenes=3)
    explainer = LONGFORM_TEMPLATES["landscape-explainer"]

    # Valid on pro (600s) and business (1800s)
    validate_timeline_for_template_and_plan(tl_16_9, explainer, PLANS["pro"])
    validate_timeline_for_template_and_plan(tl_16_9, explainer, PLANS["business"])

    # Refused on free (60s shorts-only)
    with pytest.raises(LongformPlanRestrictionError):
        validate_timeline_for_template_and_plan(tl_16_9, explainer, PLANS["free"])

    # Refused when template does not declare 16:9 / long-form
    with pytest.raises(LongformValidationError):
        validate_timeline_for_template_and_plan(tl_16_9, TEMPLATES["bold"], PLANS["business"])

    # Refused when template has a tighter max_duration_s than the timeline
    capped_tpl = Template(
        id="capped-landscape",
        name="Capped Landscape",
        description="16:9 template capped at 180s",
        canvas=LANDSCAPE_CANVAS,
        caption_style=CaptionStyle(),
        motion_pattern=["none"],
        words_per_caption=5,
        tts_words_per_minute=160,
        tail_ms=500,
        allows_longform=True,
        max_duration_s=180,
    )
    assert effective_max_duration_s(capped_tpl, PLANS["business"]) == 180
    with pytest.raises(LongformValidationError, match="effective limit"):
        validate_timeline_for_template_and_plan(tl_16_9, capped_tpl, PLANS["business"])

    # Tighter custom plan cap overrides template
    tight_plan = Plan("custom", 1000, 2, 200)
    with pytest.raises(LongformValidationError, match="effective limit"):
        validate_timeline_for_template_and_plan(tl_16_9, explainer, tight_plan)


# --- 2. Real FFmpeg multi-minute (>= 120s) 16:9 render, segment resume, cancel, and verify.json ---


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="ffmpeg/ffprobe required")
def test_multi_minute_16_9_render_resume_cancel_and_verify(tmp_path: Path) -> None:
    asset_root = tmp_path / "job"
    work_dir = asset_root / "work"
    out_mp4 = asset_root / "output.mp4"

    # 126 seconds (2m06s) across 3 x 42s 1920x1080@30fps scenes
    tl = _build_multi_minute_16_9_timeline(asset_root, duration_s=126, scenes=3)
    validate_timeline_for_template_and_plan(tl, LONGFORM_TEMPLATES["landscape-explainer"], PLANS["pro"])

    # Phase A: cancel after scene 0 finishes (leaving seg_000 cached, seg_001/002 not yet rendered).
    seen_scenes: list[str] = []

    def cancel_after_first_scene() -> bool:
        return (work_dir / "seg_000.meta.json").is_file()

    with pytest.raises(RenderCancelled):
        render(
            tl,
            asset_root,
            work_dir,
            out_mp4,
            timeout_s=180,
            progress=lambda _f, d: seen_scenes.append(d),
            is_cancelled=cancel_after_first_scene,
        )

    assert not out_mp4.exists()
    seg0 = work_dir / "seg_000.mp4"
    assert seg0.is_file()
    assert not (work_dir / "seg_001.mp4").exists()
    seg0_mtime_before = seg0.stat().st_mtime_ns
    seg0_sha_before = _sha256(seg0)

    # Phase B: resume from the exact same work_dir; seg_000 must be reused untouched.
    render(tl, asset_root, work_dir, out_mp4, timeout_s=180, is_cancelled=lambda: False)
    assert out_mp4.is_file()
    assert seg0.stat().st_mtime_ns == seg0_mtime_before
    assert _sha256(seg0) == seg0_sha_before

    # Real ffprobe verification via verify_output + direct probe
    summary = verify_output(out_mp4, tl, tolerance_ms=250)
    assert summary["width"] == 1920
    assert summary["height"] == 1080
    assert summary["orientation"] == "landscape"
    assert summary["aspect_ratio"] == "16:9"
    assert summary["video_codec"] == "h264"
    assert summary["audio_codec"] == "aac"
    assert summary["pix_fmt"] == "yuv420p"
    assert summary["duration_ms"] >= 125_000

    probed = probe(out_mp4)
    v_stream = next(s for s in probed["streams"] if s["codec_type"] == "video")
    a_stream = next(s for s in probed["streams"] if s["codec_type"] == "audio")
    assert (v_stream["width"], v_stream["height"]) == (1920, 1080)
    assert v_stream["codec_name"] == "h264" and v_stream["pix_fmt"] == "yuv420p"
    assert a_stream["codec_name"] == "aac"
    assert float(probed["format"]["duration"]) >= 125.0


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="ffmpeg/ffprobe required")
def test_chaptered_longform_cancel_and_verify_json(tmp_path: Path) -> None:
    channel = ChannelConfig.model_validate(
        {
            "audience": "Engineers",
            "niche": "Systems",
            "format": "long",
            "duration_s": 180,
            "series": [{"key": "deep-dive", "title": "Deep Dive"}],
            "calls_to_action": [],
            "disclosures": {"synthetic_media": False, "made_for_kids": False, "description_notice": ""},
        }
    )
    brief = LongformPilotBrief(
        series="deep-dive",
        title="Cancellation And Verify Check",
        chapters=[
            ChapterBrief(
                key="ch-one",
                title="Chapter One",
                script="First chapter introduces the system architecture and latency guarantees clearly.",
                target_duration_s=12.0,
            ),
            ChapterBrief(
                key="ch-two",
                title="Chapter Two",
                script="Second chapter explains monotonic attempt fencing and safe retry resumption.",
                target_duration_s=12.0,
            ),
            ChapterBrief(
                key="ch-three",
                title="Chapter Three",
                script="Third chapter covers tenant isolation and deterministic ffprobe verification.",
                target_duration_s=12.0,
            ),
        ],
        no_sources_reason="synthetic test",
        aspect_ratio="16:9",
        min_duration_s=30,
        max_duration_s=45,
    )

    ep_dir = tmp_path / "ep"
    # Cancel after chapter 0 completes -> raises LongformCancelledError, leaves chapter 0 cached
    with pytest.raises(LongformCancelledError):
        build_longform_package(
            channel,
            brief,
            ep_dir,
            plan=PLANS["pro"],
            is_cancelled=lambda: (ep_dir / "chapters" / "00-ch-one" / "chapter_manifest.json").is_file(),
        )
    assert not (ep_dir / "output.mp4").exists()

    # Resume -> reuses chapter 0, finishes chapters 1 & 2, writes verify.json + verification.json
    manifest = build_longform_package(channel, brief, ep_dir, plan=PLANS["pro"])
    assert manifest["chapter_reuse"]["ch-one"] is True
    assert manifest["chapter_reuse"]["ch-two"] is False
    verify_json = json.loads((ep_dir / "verify.json").read_text(encoding="utf-8"))
    assert verify_json["ok"] is True
    assert verify_json["width"] == 1920 and verify_json["height"] == 1080
    assert verify_json["orientation"] == "landscape" and verify_json["aspect_ratio"] == "16:9"
    assert verify_json["plan"] == "pro" and verify_json["max_video_seconds"] == 600


# --- 3. DB-backed HTTP API, Quotas, Tenant Isolation, GraphQL & MCP tests ---


@pytest.mark.db
class TestLongformApiGraphqlMcp:
    @pytest.fixture(autouse=True)
    def _no_enqueue(self, monkeypatch) -> list[uuid.UUID]:
        import video_studio.api  # noqa: F401  (api mounts longform_api: load api first)

        queued: list[uuid.UUID] = []
        monkeypatch.setattr("video_studio.worker.enqueue", lambda jid: queued.append(jid))
        monkeypatch.setattr("video_studio.longform_api.enqueue", lambda jid: queued.append(jid))
        return queued

    def test_policy_templates_validate_and_plan_restrictions(self, client, make_tenant) -> None:
        _, h_free = make_tenant("lf-free", plan="free")
        _, h_pro = make_tenant("lf-pro", plan="pro")
        _, h_biz = make_tenant("lf-biz", plan="business")

        # Policy reflects docs/DECISIONS.md limits per plan
        p_free = client.get("/v1/longform/policy", headers=h_free).json()
        assert p_free["longform_allowed"] is False and p_free["max_video_seconds"] == 60
        assert p_free["supported_orientations"] == ["9:16"]
        assert p_free["decision_ref"] == DECISION_DOC_REL

        p_pro = client.get("/v1/longform/policy", headers=h_pro).json()
        assert p_pro["longform_allowed"] is True and p_pro["max_video_seconds"] == 600
        assert p_pro["supported_orientations"] == ["9:16", "16:9"]

        p_biz = client.get("/v1/longform/policy", headers=h_biz).json()
        assert p_biz["longform_allowed"] is True and p_biz["max_video_seconds"] == 1800

        # Free plan gets 403 on POST /v1/longform/jobs
        r_free = client.post(
            "/v1/longform/jobs",
            json={"topic": "Free longform attempt", "template": "landscape-explainer", "target_duration_s": 240},
            headers=h_free,
        )
        assert r_free.status_code == 403

        # 9:16 short template rejected for long-form 16:9 (422)
        r_short_tpl = client.post(
            "/v1/longform/jobs",
            json={"topic": "Short template on longform", "template": "bold", "target_duration_s": 240},
            headers=h_pro,
        )
        assert r_short_tpl.status_code == 422

        # Duration > pro plan's 600s rejected (422), while allowed on business (1800s -> 202)
        r_over_pro = client.post(
            "/v1/longform/jobs",
            json={"topic": "15 minute documentary", "template": "landscape-documentary", "target_duration_s": 900},
            headers=h_pro,
        )
        assert r_over_pro.status_code == 422

        r_ok_biz = client.post(
            "/v1/longform/jobs",
            json={"topic": "15 minute documentary", "template": "landscape-documentary", "target_duration_s": 900},
            headers=h_biz,
        )
        assert r_ok_biz.status_code == 202, r_ok_biz.text
        biz_job = r_ok_biz.json()
        assert biz_job["canvas"] == [1920, 1080]
        assert biz_job["aspect_ratio"] == "16:9"
        assert biz_job["effective_max_duration_s"] == 1800

        # Validate endpoint reports exact quota and errors
        v_bad = client.post(
            "/v1/longform/validate",
            json={"template": "bold", "orientation": "16:9", "target_duration_s": 240},
            headers=h_pro,
        ).json()
        assert v_bad["valid"] is False and v_bad["allowed"] is False

        v_ok = client.post(
            "/v1/longform/validate",
            json={"template": "landscape-explainer", "orientation": "16:9", "target_duration_s": 300},
            headers=h_pro,
        ).json()
        assert v_ok["valid"] is True and v_ok["allowed"] is True and v_ok["effective_max_duration_s"] == 600

    def test_custom_16_9_template_and_post_v1_jobs_plan_gate(self, client, make_tenant) -> None:
        _, h_free = make_tenant("lf-ct-free", plan="free")
        _, h_pro = make_tenant("lf-ct-pro", plan="pro")

        tpl_payload = {
            "id": "widescreen-studio",
            "name": "Widescreen Studio",
            "description": "Custom 16:9 long-form template",
            "canvas": [1920, 1080],
            "allows_longform": True,
            "max_duration_s": 480,
        }
        r_create = client.post("/v1/templates", json=tpl_payload, headers=h_pro)
        assert r_create.status_code == 201, r_create.text
        created = r_create.json()
        assert created["canvas"] == [1920, 1080]
        assert created["orientation"] == "landscape"
        assert created["aspect_ratio"] == "16:9"
        assert created["allows_longform"] is True
        assert created["max_duration_s"] == 480
        assert created["preview_dimensions"] == [960, 540]

        # Appears in /v1/longform/templates for pro tenant, not for free tenant
        pro_tpls = {t["id"]: t for t in client.get("/v1/longform/templates", headers=h_pro).json()}
        assert "widescreen-studio" in pro_tpls
        assert pro_tpls["widescreen-studio"]["effective_max_duration_s"] == 480
        free_tpls = {t["id"] for t in client.get("/v1/longform/templates", headers=h_free).json()}
        assert "widescreen-studio" not in free_tpls

        # Custom 16:9 template created on free tenant is blocked on POST /v1/jobs (403)
        r_free_tpl = client.post("/v1/templates", json=tpl_payload, headers=h_free)
        assert r_free_tpl.status_code == 201
        r_free_job = client.post(
            "/v1/jobs", json={"topic": "Free 16:9 job", "template": "widescreen-studio"}, headers=h_free
        )
        assert r_free_job.status_code == 403

        # Allowed on pro tenant via POST /v1/jobs
        r_pro_job = client.post(
            "/v1/jobs", json={"topic": "Pro 16:9 job", "template": "widescreen-studio"}, headers=h_pro
        )
        assert r_pro_job.status_code == 202

    def test_quotas_idempotency_cancel_tenant_isolation_and_verify_endpoint(
        self, client, make_tenant, data_dir
    ) -> None:
        tid_a, h_a = make_tenant("lf-iso-a", plan="pro")
        _, h_b = make_tenant("lf-iso-b", plan="pro")

        # Monthly quota enforcement: leave 200s remaining in pro's monthly render quota
        pro_consumed_ms = (PLANS["pro"].monthly_render_seconds - 200) * 1000
        with session_scope() as db:
            db.add(
                Job(
                    tenant_id=uuid.UUID(tid_a),
                    topic="prior month usage",
                    status=JobStatus.SUCCEEDED,
                    result={"duration_ms": pro_consumed_ms},
                    finished_at=utcnow() - timedelta(minutes=2),
                )
            )

        # Requesting 300s exceeds remaining 200s -> 429 with Retry-After
        r_over = client.post(
            "/v1/longform/jobs",
            json={"topic": "Over remaining quota", "template": "landscape-explainer", "target_duration_s": 300},
            headers=h_a,
        )
        assert r_over.status_code == 429
        assert int(r_over.headers["Retry-After"]) > 0

        # Requesting 180s fits remaining 200s -> 202; Idempotency-Key replays cleanly, conflicts on diff body
        body = {"topic": "Fits remaining quota", "template": "landscape-explainer", "target_duration_s": 180}
        r1 = client.post("/v1/longform/jobs", json=body, headers={**h_a, "Idempotency-Key": "lf-idem-1"})
        assert r1.status_code == 202, r1.text
        job_id = r1.json()["id"]

        r_replay = client.post("/v1/longform/jobs", json=body, headers={**h_a, "Idempotency-Key": "lf-idem-1"})
        assert r_replay.status_code == 202 and r_replay.json()["id"] == job_id

        r_conflict = client.post(
            "/v1/longform/jobs",
            json={**body, "topic": "Different topic"},
            headers={**h_a, "Idempotency-Key": "lf-idem-1"},
        )
        assert r_conflict.status_code == 409

        # Strict 404 tenant isolation for Tenant B
        for resp in (
            client.get(f"/v1/longform/jobs/{job_id}", headers=h_b),
            client.post(f"/v1/longform/jobs/{job_id}/cancel", headers=h_b),
            client.get(f"/v1/longform/jobs/{job_id}/verify", headers=h_b),
            client.get(f"/v1/longform/jobs/{job_id}/files/verify.json", headers=h_b),
        ):
            assert resp.status_code == 404
        assert client.get("/v1/longform/jobs", headers=h_b).json() == []

        # Cancel frees the reserved quota so another 180s job can be admitted
        r_cancel = client.post(f"/v1/longform/jobs/{job_id}/cancel", headers=h_a)
        assert r_cancel.status_code == 200 and r_cancel.json()["status"] == "cancelled"

        r2 = client.post("/v1/longform/jobs", json=body, headers=h_a)
        assert r2.status_code == 202
        job2_id = r2.json()["id"]

        # Unfinished job returns 409 on /verify
        assert client.get(f"/v1/longform/jobs/{job2_id}/verify", headers=h_a).status_code == 409

        # Mark succeeded and write verify.json -> 200 for owner, 404 for Tenant B & traversal
        jdir = job_dir(data_dir, uuid.UUID(tid_a), uuid.UUID(job2_id))
        jdir.mkdir(parents=True, exist_ok=True)
        verify_payload = {
            "ok": True,
            "width": 1920,
            "height": 1080,
            "orientation": "landscape",
            "aspect_ratio": "16:9",
            "duration_ms": 180_000,
        }
        (jdir / "verify.json").write_text(json.dumps(verify_payload), encoding="utf-8")
        with session_scope() as db:
            j = db.get(Job, uuid.UUID(job2_id))
            j.status = JobStatus.SUCCEEDED
            j.result = verify_payload
            j.finished_at = utcnow()

        assert client.get(f"/v1/longform/jobs/{job2_id}/verify", headers=h_a).json() == verify_payload
        assert client.get(f"/v1/longform/jobs/{job2_id}/files/verify.json", headers=h_a).status_code == 200
        assert client.get(f"/v1/longform/jobs/{job2_id}/files/secret.txt", headers=h_a).status_code == 404
        assert client.get(f"/v1/longform/jobs/{job2_id}/verify", headers=h_b).status_code == 404

    def test_graphql_and_mcp_parity(self, client, make_tenant) -> None:
        _, h_pro = make_tenant("lf-gql-pro", plan="pro")
        _, h_other = make_tenant("lf-gql-other", plan="pro")

        # GraphQL queries & mutations
        gql_q = client.post(
            "/v1/graphql",
            json={
                "query": """
                query {
                  longformPolicy { plan longformAllowed maxVideoSeconds decisionRef }
                  longformTemplates { id aspectRatio canvas effectiveMaxDurationS allowedOnPlan }
                }
                """
            },
            headers=h_pro,
        )
        assert gql_q.status_code == 200, gql_q.text
        gql_data = gql_q.json()["data"]
        assert gql_data["longformPolicy"]["plan"] == "pro"
        assert gql_data["longformPolicy"]["longformAllowed"] is True
        assert gql_data["longformPolicy"]["maxVideoSeconds"] == 600
        assert any(t["id"] == "landscape-explainer" for t in gql_data["longformTemplates"])

        gql_m = client.post(
            "/v1/graphql",
            json={
                "query": """
                mutation {
                  validateLongform(template: "landscape-explainer", orientation: "16:9", targetDurationS: 240) {
                    valid allowed effectiveMaxDurationS
                  }
                  createLongformJob(
                    topic: "GraphQL 16:9 Episode",
                    template: "landscape-explainer",
                    targetDurationS: 240
                  ) {
                    id status aspectRatio canvas
                  }
                }
                """
            },
            headers=h_pro,
        )
        assert gql_m.status_code == 200, gql_m.text
        m_data = gql_m.json()["data"]
        assert m_data["validateLongform"]["valid"] is True
        created_id = m_data["createLongformJob"]["id"]
        assert m_data["createLongformJob"]["canvas"] == [1920, 1080]

        gql_cancel = client.post(
            "/v1/graphql",
            json={"query": f'mutation {{ cancelLongformJob(id: "{created_id}") {{ id status }} }}'},
            headers=h_pro,
        )
        assert gql_cancel.status_code == 200
        assert gql_cancel.json()["data"]["cancelLongformJob"]["status"] == "cancelled"

        # MCP tools via real in-memory session
        pytest.importorskip("mcp")
        from mcp.shared.memory import create_connected_server_and_client_session

        from video_studio.client import Client, ClientConfig
        from video_studio.mcp_server import build_server

        def _make_client(headers):
            key = headers["Authorization"].removeprefix("Bearer ")
            client.headers.update(headers)
            return Client(ClientConfig(url=str(client.base_url), api_key=key), http=client)

        server = build_server(client_factory=lambda: _make_client(h_pro))
        other_server = build_server(client_factory=lambda: _make_client(h_other))

        async def _exercise():
            async with create_connected_server_and_client_session(server) as session:
                pol = await session.call_tool("get_longform_policy", {})
                assert not pol.isError
                assert json.loads(pol.content[0].text)["max_video_seconds"] == 600

                tpls = await session.call_tool("list_longform_templates", {})
                assert not tpls.isError
                tpl_items = tpls.structuredContent["result"]
                assert any(t["id"] == "landscape-explainer" for t in tpl_items)

                val = await session.call_tool(
                    "validate_longform_job",
                    {"template": "landscape-explainer", "orientation": "16:9", "target_duration_s": 240},
                )
                assert not val.isError
                assert json.loads(val.content[0].text)["valid"] is True

                created = await session.call_tool(
                    "create_longform_job",
                    {"topic": "MCP 16:9 Episode", "template": "landscape-explainer", "target_duration_s": 240},
                )
                assert not created.isError
                jid = json.loads(created.content[0].text)["id"]

                listed = await session.call_tool("list_longform_jobs", {})
                assert not listed.isError
                listed_items = listed.structuredContent["result"]
                assert any(j["id"] == jid for j in listed_items)

                got = await session.call_tool("get_longform_job", {"job_id": jid})
                assert not got.isError

                canc = await session.call_tool("cancel_longform_job", {"job_id": jid})
                assert not canc.isError
                assert json.loads(canc.content[0].text)["status"] == "cancelled"

                return jid

            return ""

        jid = anyio.run(_exercise)

        async def _check_isolation():
            async with create_connected_server_and_client_session(other_server) as session:
                res = await session.call_tool("get_longform_job", {"job_id": jid})
                assert res.isError
                assert json.loads(res.content[0].text)["error"]["code"] == "not_found"

        anyio.run(_check_isolation)
