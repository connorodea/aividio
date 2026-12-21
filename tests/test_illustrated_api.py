"""HTTP API & tenant-isolation tests for `/v1/illustrated/*` (VS-15-002)."""

from __future__ import annotations

import base64
import uuid
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from video_studio import api, illustrated_api
from video_studio.illustrate.pipeline import synthesize_tone_wav

TENANT_A = uuid.UUID("00000000-0000-4000-8000-0000000000a1")
TENANT_B = uuid.UUID("00000000-0000-4000-8000-0000000000b2")

REF_PROFILE = {
    "duration_s": 600.0,
    "width": 1920,
    "height": 1080,
    "fps": 24.0,
    "word_count": 1600,
    "wpm": 160.0,
    "chapter_count": 2,
    "chapter_lengths_s": [300.0, 300.0],
    "cut_times_s": [2.0, 4.0],
    "cuts_per_min": 15.0,
    "shot_lengths": {"median": 2.0, "mean": 2.1, "p10": 1.2, "p90": 3.5, "count": 100},
    "scene_threshold": 0.3,
}

CHAPTERS = [
    {
        "chapter_id": "ch_intro",
        "title": "Opening Idea",
        "year_stamp": "1970",
        "sentences": ["In 1970 researchers ran a classic test."],
    },
    {
        "chapter_id": "ch_end",
        "title": "Final Takeaway",
        "sentences": ["Over 80 percent noticed the red dot."],
    },
]


def _client_for(tenant_id: uuid.UUID | None) -> TestClient:
    app = FastAPI()
    app.include_router(illustrated_api.router)
    if tenant_id is not None:
        app.dependency_overrides[api.current_tenant] = lambda: tenant_id
    return TestClient(app)


def test_illustrated_routes_require_auth():
    tc = _client_for(None)
    assert tc.get("/v1/illustrated/styles").status_code == 401
    assert tc.get("/v1/illustrated/styles/editorial-ink").status_code == 401
    assert tc.get("/v1/illustrated/episodes").status_code == 401
    assert tc.get("/v1/illustrated/episodes/ep_123").status_code == 401
    assert tc.post("/v1/illustrated/plan", json={}).status_code == 401


def test_illustrated_api_full_flow_and_tenant_isolation(tmp_path, monkeypatch):
    monkeypatch.setattr(illustrated_api, "get_settings", lambda: SimpleNamespace(data_dir=tmp_path))
    tc_a = _client_for(TENANT_A)
    tc_b = _client_for(TENANT_B)

    # 1. Styles catalog
    r = tc_a.get("/v1/illustrated/styles")
    assert r.status_code == 200
    body = r.json()
    assert body["template_id"] == "illustrated-explainer"
    assert body["canvas"] == [1920, 1080]
    assert "title_card" in body["shot_kinds"]
    assert "polaroid" in body["shot_kinds"]

    assert tc_a.get("/v1/illustrated/styles/editorial-ink").status_code == 200
    assert tc_a.get("/v1/illustrated/styles/missing-style").status_code == 404

    # 2. Plan
    r = tc_a.post(
        "/v1/illustrated/plan",
        json={
            "title": "Tenant A Episode",
            "chapters": CHAPTERS,
            "reference_profile": REF_PROFILE,
            "style_id": "editorial-ink",
            "total_narration_ms": 3000,
            "episode_id": "ep_tenant_a",
        },
    )
    assert r.status_code == 201, r.text
    planned = r.json()
    assert planned["episode_id"] == "ep_tenant_a"
    assert planned["plan_check"]["passed"] is True
    plan = planned["plan"]

    # 3. Validate
    r = tc_a.post("/v1/illustrated/validate", json={"plan": plan, "reference_profile": REF_PROFILE})
    assert r.status_code == 200
    assert r.json()["passed"] is True

    # 4. Character check
    r = tc_a.post("/v1/illustrated/character-check", json={"plan": plan})
    assert r.status_code == 200, r.text
    chk = r.json()
    assert chk["passed"] is True
    assert chk["structural_lock"]["passed"] is True
    assert chk["vision_check"]["passed"] is True

    # 5. Contact sheet
    r = tc_a.post(
        "/v1/illustrated/contact-sheet",
        json={"plan": plan, "episode_id": "ep_tenant_a", "include_png_b64": True},
    )
    assert r.status_code == 201, r.text
    cs = r.json()
    assert cs["contact_sheet"]["shot_count"] == len(plan["beats"])
    assert base64.b64decode(cs["contact_sheet_png_b64"]).startswith(b"\x89PNG\r\n\x1a\n")

    # 6. Render over HTTP with real narration WAV
    wav_path = synthesize_tone_wav(tmp_path / "narration.wav", 3000)
    r = tc_a.post(
        "/v1/illustrated/render",
        json={
            "plan": plan,
            "episode_id": "ep_tenant_a",
            "narration_wav_b64": base64.b64encode(wav_path.read_bytes()).decode("ascii"),
            "concurrency": 2,
        },
        headers={"Idempotency-Key": "render-a-1"},
    )
    assert r.status_code == 201, r.text
    rendered = r.json()
    assert rendered["receipt"]["ffprobe"]["width"] == 1920
    assert rendered["receipt"]["ffprobe"]["height"] == 1080
    assert rendered["receipt"]["ffprobe"]["codec_name"] == "h264"
    assert rendered["receipt"]["ffprobe"]["pix_fmt"] == "yuv420p"
    assert rendered["receipt"]["ffprobe"]["within_tolerance"] is True
    assert len(rendered["receipt"]["chapters"]) == 2

    # 7. Tenant isolation: Tenant A sees the episode; Tenant B gets 404 and empty list!
    list_a = tc_a.get("/v1/illustrated/episodes")
    assert list_a.status_code == 200
    assert [row["episode_id"] for row in list_a.json()] == ["ep_tenant_a"]

    show_a = tc_a.get("/v1/illustrated/episodes/ep_tenant_a")
    assert show_a.status_code == 200
    assert show_a.json()["metadata"]["chapters"]

    list_b = tc_b.get("/v1/illustrated/episodes")
    assert list_b.status_code == 200
    assert list_b.json() == []

    show_b = tc_b.get("/v1/illustrated/episodes/ep_tenant_a")
    assert show_b.status_code == 404
