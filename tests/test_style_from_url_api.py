"""REST API integration tests for Style-from-URL (tenant isolation, quota, edit, save, rerun, previews)."""

from __future__ import annotations

import shutil
import uuid
from pathlib import Path
from unittest import mock

import pytest
from sqlalchemy import select

from tests.test_style_from_url import _make_known_fixture_mp4
from video_studio import style_from_url_service
from video_studio.config import get_settings
from video_studio.db import Job, session_scope
from video_studio.intel import profile as ref_profile

pytestmark = pytest.mark.db


def test_style_from_url_full_lifecycle_edit_save_rerun_and_tenant_isolation(
    client,
    make_tenant,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg/ffprobe required")

    monkeypatch.setattr("video_studio.worker.enqueue", mock.Mock())
    _, auth_a = make_tenant(f"style-a-{uuid.uuid4().hex[:8]}")
    _, auth_b = make_tenant(f"style-b-{uuid.uuid4().hex[:8]}")

    # 1. Create with Idempotency-Key (202), replay returns same id, mismatched body returns 409
    create_resp = client.post(
        "/v1/templates/from-url",
        json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "name": "Viral Hook Look"},
        headers={**auth_a, "Idempotency-Key": "style-idem-1"},
    )
    assert create_resp.status_code == 202, create_resp.text
    created = create_resp.json()
    style_id = created["id"]
    job_id = created["job_id"]
    assert created["status"] == "queued"
    assert created["platform"] == "youtube"
    assert created["tier"] == "draft"
    assert created["paid_model_calls"] == 0

    replay = client.post(
        "/v1/templates/from-url",
        json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "name": "Viral Hook Look"},
        headers={**auth_a, "Idempotency-Key": "style-idem-1"},
    )
    assert replay.status_code == 202 and replay.json()["id"] == style_id

    conflict = client.post(
        "/v1/templates/from-url",
        json={"url": "https://www.youtube.com/watch?v=otherVideo99", "name": "Different"},
        headers={**auth_a, "Idempotency-Key": "style-idem-1"},
    )
    assert conflict.status_code == 409

    # 2. Execute staged worker job offline with a local fixture MP4
    fixture_mp4 = _make_known_fixture_mp4(tmp_path / "api_fixture", duration_s=10.5, bpm=120.0)
    provider = ref_profile.OfflineProfileMediaProvider(
        fixture_mp4,
        captions_text="Hook fast now with bold captions and crisp pacing. Subscribe today.",
    )
    with session_scope() as db:
        job_row = db.scalar(select(Job).where(Job.id == uuid.UUID(job_id)))
        assert job_row is not None
        result = style_from_url_service.execute_style_job(
            job_row,
            get_settings(),
            provider=provider,
        )
    assert result["paid_model_calls"] == 0
    assert result["completeness"] == "full"

    # 3. Inspect status, list, events, report, preview.png, sample.mp4
    st = client.get(f"/v1/templates/from-url/{style_id}", headers=auth_a)
    assert st.status_code == 200, st.text
    st_body = st.json()
    assert st_body["status"] == "succeeded"
    assert st_body["template_draft"]["name"] == "Viral Hook Look"
    assert st_body["preview_url"].endswith("/preview.png")
    assert st_body["sample_video_url"].endswith("/sample.mp4")
    assert all(st_body["stages"][k]["status"] == "succeeded" for k in ("fetch", "analyze", "synthesize", "preview"))

    listed = client.get("/v1/templates/from-url", headers=auth_a)
    assert listed.status_code == 200
    assert [r["id"] for r in listed.json()] == [style_id]

    ev = client.get(f"/v1/templates/from-url/{style_id}/events", headers=auth_a)
    assert ev.status_code == 200
    assert len(ev.json()["events"]) >= 5

    rep = client.get(f"/v1/templates/from-url/{style_id}/report", headers=auth_a)
    assert rep.status_code == 200
    rep_body = rep.json()
    assert rep_body["completeness"] == "full"
    assert len(rep_body["field_citations"]) >= 10
    assert len(rep_body["storyboard_skeleton"]) >= 3
    assert "# Style Report: Viral Hook Look" in rep_body["report_markdown"]

    png_res = client.get(f"/v1/templates/from-url/{style_id}/preview.png", headers=auth_a)
    assert png_res.status_code == 200 and png_res.headers["content-type"].startswith("image/png")
    assert png_res.content[:8] == b"\x89PNG\r\n\x1a\n"

    mp4_res = client.get(f"/v1/templates/from-url/{style_id}/sample.mp4", headers=auth_a)
    assert mp4_res.status_code == 200 and mp4_res.headers["content-type"].startswith("video/mp4")
    assert len(mp4_res.content) > 5000

    # 4. Edit & rename draft
    edited = client.patch(
        f"/v1/templates/from-url/{style_id}",
        json={
            "id": "viral-hook-custom",
            "name": "Viral Hook Renamed",
            "tts_words_per_minute": 175,
            "caption_style": {"text_color": "#00FFAA", "font_size": 74},
        },
        headers=auth_a,
    )
    assert edited.status_code == 200, edited.text
    ed_body = edited.json()
    assert ed_body["template_draft"]["id"] == "viral-hook-custom"
    assert ed_body["template_draft"]["name"] == "Viral Hook Renamed"
    assert ed_body["template_draft"]["tts_words_per_minute"] == 175
    assert ed_body["template_draft"]["caption_style"]["text_color"] == "#00FFAA"
    # User edit recorded in citations
    cits = {c["field"]: c for c in ed_body["field_citations"]}
    assert cits["tts_words_per_minute"]["rule"] == "user_override"

    # 5. Save as VS-08-008 custom template and verify it appears in /v1/templates catalog
    saved = client.post(
        f"/v1/templates/from-url/{style_id}/save",
        json={},
        headers=auth_a,
    )
    assert saved.status_code == 201, saved.text
    assert saved.json()["saved_template_id"] == "viral-hook-custom"

    catalog = client.get("/v1/templates", headers=auth_a)
    assert catalog.status_code == 200
    assert any(t["id"] == "viral-hook-custom" and t["origin"] == "tenant" for t in catalog.json())

    # 6. Strict cross-tenant 404 isolation across every single route
    for resp in (
        client.get(f"/v1/templates/from-url/{style_id}", headers=auth_b),
        client.get(f"/v1/templates/from-url/{style_id}/events", headers=auth_b),
        client.get(f"/v1/templates/from-url/{style_id}/report", headers=auth_b),
        client.patch(f"/v1/templates/from-url/{style_id}", json={"name": "Hijack"}, headers=auth_b),
        client.post(f"/v1/templates/from-url/{style_id}/save", json={}, headers=auth_b),
        client.post(f"/v1/templates/from-url/{style_id}/rerun", json={"from_stage": "synthesize"}, headers=auth_b),
        client.get(f"/v1/templates/from-url/{style_id}/preview.png", headers=auth_b),
        client.get(f"/v1/templates/from-url/{style_id}/sample.mp4", headers=auth_b),
        client.delete(f"/v1/templates/from-url/{style_id}", headers=auth_b),
    ):
        assert resp.status_code == 404, (
            f"expected 404 for cross-tenant {resp.request.method} {resp.request.url}, got {resp.status_code}"
        )

    # 7. Resumable re-run from `synthesize` skips `fetch` and `analyze` using cached artifacts
    rerun = client.post(
        f"/v1/templates/from-url/{style_id}/rerun",
        json={"from_stage": "synthesize", "render_sample": False},
        headers=auth_a,
    )
    assert rerun.status_code == 202, rerun.text
    rerun_job_id = rerun.json()["job_id"]
    with session_scope() as db:
        job_row2 = db.scalar(select(Job).where(Job.id == uuid.UUID(rerun_job_id)))
        assert job_row2 is not None
        style_from_url_service.execute_style_job(job_row2, get_settings())

    after_rerun = client.get(f"/v1/templates/from-url/{style_id}", headers=auth_a).json()
    assert after_rerun["status"] == "succeeded"
    assert after_rerun["stages"]["fetch"]["resumed_from_cache"] is True
    assert after_rerun["stages"]["analyze"]["resumed_from_cache"] is True
    assert after_rerun["stages"]["synthesize"]["resumed_from_cache"] is False

    # 8. Delete cleans up
    deleted = client.delete(f"/v1/templates/from-url/{style_id}", headers=auth_a)
    assert deleted.status_code == 200
    assert client.get(f"/v1/templates/from-url/{style_id}", headers=auth_a).status_code == 404


def test_style_from_url_enforces_per_tenant_daily_quota(
    client,
    make_tenant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("video_studio.worker.enqueue", mock.Mock())
    settings = get_settings()
    monkeypatch.setattr(settings, "style_from_url_daily_quota_free", 1)
    _, auth = make_tenant(f"style-quota-{uuid.uuid4().hex[:8]}", plan="free")

    r1 = client.post(
        "/v1/templates/from-url",
        json={"url": "https://www.youtube.com/watch?v=quota00001"},
        headers=auth,
    )
    assert r1.status_code == 202, r1.text

    # Cancel first job so concurrency limit does not mask daily quota check
    client.post(f"/v1/jobs/{r1.json()['job_id']}/cancel", headers=auth)

    r2 = client.post(
        "/v1/templates/from-url",
        json={"url": "https://www.youtube.com/watch?v=quota00002"},
        headers=auth,
    )
    assert r2.status_code == 429, r2.text
    assert "Retry-After" in r2.headers
    assert "quota" in r2.text.lower()
