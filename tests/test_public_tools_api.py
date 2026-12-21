"""Integration tests for free public tools HTTP API, HTML pages, per-IP rate limiting,
media-rights downloader ban, offline fallback, and strict 404 cross-tenant isolation (VS-09-005)."""

from __future__ import annotations

import base64
import io
import uuid

import pytest
from PIL import Image, ImageDraw

from video_studio import public_tools as pt
from video_studio import public_tools_api


@pytest.fixture(autouse=True)
def _fresh_public_limiter():
    public_tools_api.reset_public_limiter()
    yield
    public_tools_api.reset_public_limiter()


def _frame_b64(*, draw_in_bottom_danger: bool = False) -> str:
    img = Image.new("RGB", (540, 960), (16, 22, 34))
    draw = ImageDraw.Draw(img)
    for y in range(360, 420, 8):
        draw.line([(100, y), (380, y)], fill=(255, 255, 255), width=3)
    if draw_in_bottom_danger:
        for y in range(800, 940, 6):
            draw.line([(40, y), (480, y)], fill=(255, 240, 0), width=3)
        for x in range(40, 480, 10):
            draw.line([(x, 800), (x, 940)], fill=(255, 255, 255), width=2)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def test_public_html_pages_require_no_login_and_block_downloaders(client) -> None:
    index = client.get("/tools", headers={"X-Forwarded-For": "198.51.100.1"})
    assert index.status_code == 200
    assert "text/html" in index.headers["content-type"]
    assert "/tools/script-generator" in index.text
    assert "/tools/hook-generator" in index.text
    assert "/tools/safe-zone-checker" in index.text
    assert "/tools/srt-vtt-converter" in index.text
    assert "docs/MEDIA_RIGHTS.md" in index.text

    for slug in ("script-generator", "hook-generator", "safe-zone-checker", "srt-vtt-converter"):
        page = client.get(f"/tools/{slug}", headers={"X-Forwarded-For": "198.51.100.1"})
        assert page.status_code == 200, slug
        assert "text/html" in page.headers["content-type"]
        assert "application/ld+json" in page.text

    # Prohibited platform video downloader slugs are explicitly rejected with 422
    for bad_slug in ("youtube-downloader", "tiktok-downloader", "instagram-reel-ripper", "yt-dlp"):
        resp = client.get(f"/tools/{bad_slug}", headers={"X-Forwarded-For": "198.51.100.1"})
        assert resp.status_code == 422, bad_slug
        assert "MEDIA_RIGHTS.md" in resp.text

    # Unknown benign slug returns 404
    missing = client.get("/tools/does-not-exist", headers={"X-Forwarded-For": "198.51.100.1"})
    assert missing.status_code == 404


def test_public_tools_endpoints_work_without_login_and_use_offline_fallback(client, monkeypatch) -> None:
    # Ensure no LLM keys are configured -> generators must use deterministic offline fallback
    monkeypatch.setattr(public_tools_api, "_has_configured_llm_key", lambda: False)
    ip = {"X-Forwarded-For": "203.0.113.20"}

    # Catalog
    cat = client.get("/v1/public-tools", headers=ip)
    assert cat.status_code == 200
    cat_body = cat.json()
    assert cat_body["auth_required"] is False
    assert cat_body["offline_fallback_enabled"] is True
    assert cat_body["platform_video_downloaders_allowed"] is False
    assert len(cat_body["tools"]) == 4

    # Script generator (offline fallback)
    script = client.post(
        "/v1/public-tools/script",
        json={
            "topic": "How tidal turbines convert ocean currents into power",
            "target_duration_s": 45,
            "tone": "cinematic",
        },
        headers=ip,
    )
    assert script.status_code == 200, script.text
    s_body = script.json()
    assert s_body["mode"] == "offline_fallback"
    assert s_body["template"] == "cinematic"
    assert s_body["scenes"][0]["role"] == "hook"
    assert s_body["scenes"][-1]["role"] == "cta"
    assert "[visual:" in s_body["formatted_script"]

    # Hook generator (offline fallback)
    hooks = client.post(
        "/v1/public-tools/hooks",
        json={"topic": "Repeatable 9:16 vertical video pipelines", "count": 5},
        headers=ip,
    )
    assert hooks.status_code == 200, hooks.text
    h_body = hooks.json()
    assert h_body["mode"] == "offline_fallback"
    assert len(h_body["hooks"]) == 5
    assert all(0.5 <= h["estimated_spoken_s"] <= 3.0 for h in h_body["hooks"])

    # Safe-zone checker: safe box + safe frame
    sz_ok = client.post(
        "/v1/public-tools/safe-zone/check",
        json={
            "overlay_boxes": [{"label": "caption", "x": 96, "y": 980, "width": 760, "height": 180}],
            "image_base64": _frame_b64(draw_in_bottom_danger=False),
        },
        headers=ip,
    )
    assert sz_ok.status_code == 200, sz_ok.text
    assert sz_ok.json()["all_platforms_safe"] is True

    # Safe-zone checker: bottom occlusion flagged across all 3 platforms
    sz_bad = client.post(
        "/v1/public-tools/safe-zone/check",
        json={
            "overlay_boxes": [{"label": "low_sub", "x": 80, "y": 1680, "width": 860, "height": 180}],
            "image_base64": _frame_b64(draw_in_bottom_danger=True),
        },
        headers=ip,
    )
    assert sz_bad.status_code == 200, sz_bad.text
    assert sz_bad.json()["all_platforms_safe"] is False

    # Safe-zone annotated PNG guide
    guide = client.post(
        "/v1/public-tools/safe-zone/guide.png",
        json={"overlay_boxes": [{"label": "caption", "x": 96, "y": 980, "width": 760, "height": 180}]},
        headers=ip,
    )
    assert guide.status_code == 200
    assert guide.headers["content-type"] == "image/png"
    with Image.open(io.BytesIO(guide.content)) as im:
        assert im.size == (1080, 1920)

    # Lossless SRT <-> WebVTT round-trip
    srt_in = (
        "1\n00:00:00,250 --> 00:00:02,600\nHook line one.\n\n"
        "2\n00:00:02,600 --> 00:00:05,100\nKeep captions in the safe zone.\n"
    )
    to_vtt = client.post(
        "/v1/public-tools/subtitles/convert",
        json={"payload": srt_in, "target_format": "vtt"},
        headers=ip,
    )
    assert to_vtt.status_code == 200, to_vtt.text
    vtt_text = to_vtt.json()["content"]
    assert vtt_text.startswith("WEBVTT\n\n")
    assert to_vtt.json()["cue_count"] == 2

    back_srt = client.post(
        "/v1/public-tools/subtitles/convert",
        json={"payload": vtt_text, "target_format": "srt"},
        headers=ip,
    )
    assert back_srt.status_code == 200
    assert pt.parse_srt(back_srt.json()["content"]) == pt.parse_srt(srt_in)


def test_public_tools_fallback_when_configured_llm_hook_fails(client, monkeypatch) -> None:
    monkeypatch.setattr(public_tools_api, "_has_configured_llm_key", lambda: True)
    monkeypatch.setattr(
        public_tools_api, "_SCRIPT_LLM_FN", lambda _req: (_ for _ in ()).throw(RuntimeError("sk-secret"))
    )
    monkeypatch.setattr(public_tools_api, "_HOOKS_LLM_FN", lambda _req: [])

    s = client.post("/v1/public-tools/script", json={"topic": "How bridges handle wind resonance"})
    assert s.status_code == 200
    assert s.json()["mode"] == "offline_fallback"
    assert s.json()["fallback_used"] is True
    assert "sk-secret" not in s.text

    h = client.post("/v1/public-tools/hooks", json={"topic": "How bridges handle wind resonance", "count": 3})
    assert h.status_code == 200
    assert h.json()["mode"] == "offline_fallback"
    assert h.json()["fallback_used"] is True
    assert len(h.json()["hooks"]) == 3


def test_public_tools_enforce_per_ip_rate_limit_ipv4_and_ipv6_slash64(client) -> None:
    now = [5000.0]
    limiter = pt.PublicIpRateLimiter(
        clock=lambda: now[0],
        limits={
            "script": pt.Limit(capacity=2, refill_per_s=0.5),
            "hooks": pt.Limit(capacity=2, refill_per_s=0.5),
            "pages": pt.Limit(capacity=1, refill_per_s=0.5),
        },
    )
    public_tools_api.reset_public_limiter(limiter)

    # IPv4 client hits 429 on 3rd request, with Retry-After header
    for _ in range(2):
        r = client.post(
            "/v1/public-tools/script",
            json={"topic": "How sonar maps ocean trenches"},
            headers={"X-Forwarded-For": "203.0.113.50"},
        )
        assert r.status_code == 200
    blocked = client.post(
        "/v1/public-tools/script",
        json={"topic": "How sonar maps ocean trenches"},
        headers={"X-Forwarded-For": "203.0.113.50"},
    )
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1
    assert blocked.json()["error"]["code"] == "rate_limited"

    # A distinct IPv4 is unaffected
    other_ip = client.post(
        "/v1/public-tools/script",
        json={"topic": "How sonar maps ocean trenches"},
        headers={"X-Forwarded-For": "203.0.113.51"},
    )
    assert other_ip.status_code == 200

    # Two IPv6 hosts in the same /64 share one bucket
    assert (
        client.post(
            "/v1/public-tools/hooks",
            json={"topic": "Vertical pacing tips", "count": 2},
            headers={"X-Forwarded-For": "2001:db8:abcd:0042::1"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/v1/public-tools/hooks",
            json={"topic": "Vertical pacing tips", "count": 2},
            headers={"X-Forwarded-For": "2001:db8:abcd:0042::9999"},
        ).status_code
        == 200
    )
    v6_blocked = client.post(
        "/v1/public-tools/hooks",
        json={"topic": "Vertical pacing tips", "count": 2},
        headers={"X-Forwarded-For": "2001:db8:abcd:0042:ffff::7"},
    )
    assert v6_blocked.status_code == 429

    # Public HTML pages are also per-IP rate-limited
    assert client.get("/tools", headers={"X-Forwarded-For": "198.51.100.77"}).status_code == 200
    page_blocked = client.get("/tools/script-generator", headers={"X-Forwarded-For": "198.51.100.77"})
    assert page_blocked.status_code == 429


def test_public_tools_reject_platform_downloaders_and_invalid_inputs(client) -> None:
    ip = {"X-Forwarded-For": "198.51.100.90"}

    # Prohibited third-party URLs & download/rip actions rejected with 422
    assert (
        client.post(
            "/v1/public-tools/script",
            json={"topic": "Rip https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
            headers=ip,
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/public-tools/hooks",
            json={"topic": "https://www.tiktok.com/@creator/video/123456"},
            headers=ip,
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/public-tools/script",
            json={"topic": "Ocean currents explained", "action": "download_video"},
            headers=ip,
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/public-tools/subtitles/convert",
            json={
                "payload": "1\n00:00:00,000 --> 00:00:02,000\nhttps://www.instagram.com/reel/abc/",
                "target_format": "vtt",
            },
            headers=ip,
        ).status_code
        == 422
    )

    # Validation negatives: missing safe-zone input, bad base64, malformed/overlapping SRT
    assert client.post("/v1/public-tools/safe-zone/check", json={}, headers=ip).status_code == 422
    assert (
        client.post(
            "/v1/public-tools/safe-zone/check", json={"image_base64": "!!!not-base64!!!"}, headers=ip
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/public-tools/subtitles/convert",
            json={"payload": "1\n00:00:03,000 --> 00:00:01,000\nReversed\n", "target_format": "vtt"},
            headers=ip,
        ).status_code
        == 422
    )


@pytest.mark.db
def test_public_tool_artifacts_require_auth_and_enforce_404_tenant_isolation(client, make_tenant) -> None:
    _, auth_a = make_tenant(f"pt-iso-a-{uuid.uuid4().hex[:8]}")
    _, auth_b = make_tenant(f"pt-iso-b-{uuid.uuid4().hex[:8]}")

    # Unauthenticated calls to workspace artifacts return 401
    assert client.get("/v1/public-tools/artifacts").status_code == 401
    assert (
        client.post(
            "/v1/public-tools/artifacts",
            json={"tool_kind": "script", "title": "Anon", "payload": {"formatted_script": "x"}},
        ).status_code
        == 401
    )

    # Tenant A generates a script publicly and promotes it into their workspace
    gen = client.post("/v1/public-tools/script", json={"topic": "How coral reefs form over centuries"}).json()
    saved = client.post(
        "/v1/public-tools/artifacts",
        json={"tool_kind": "script", "title": "Confidential Coral Script", "payload": gen},
        headers=auth_a,
    )
    assert saved.status_code == 201, saved.text
    aid = saved.json()["artifact_id"]

    # Tenant A can read and list
    assert client.get(f"/v1/public-tools/artifacts/{aid}", headers=auth_a).status_code == 200
    list_a = client.get("/v1/public-tools/artifacts?tool_kind=script", headers=auth_a)
    assert list_a.status_code == 200
    assert [r["artifact_id"] for r in list_a.json()] == [aid]

    # Tenant B gets 404 (never 403) on GET, DELETE, and overwrite POST; list leaks nothing
    for resp in (
        client.get(f"/v1/public-tools/artifacts/{aid}", headers=auth_b),
        client.delete(f"/v1/public-tools/artifacts/{aid}", headers=auth_b),
        client.post(
            "/v1/public-tools/artifacts",
            json={"tool_kind": "script", "title": "Hijack", "payload": {"x": 1}, "artifact_id": aid},
            headers=auth_b,
        ),
    ):
        assert resp.status_code == 404, resp.text
        assert resp.json()["error"]["code"] == "not_found"

    list_b = client.get("/v1/public-tools/artifacts", headers=auth_b)
    assert list_b.status_code == 200
    assert list_b.json() == []
    assert aid not in list_b.text and "Confidential Coral" not in list_b.text

    # Malformed/traversal artifact_id returns 404
    assert client.get("/v1/public-tools/artifacts/..%2Fsecret", headers=auth_a).status_code == 404

    # Tenant A's artifact is intact and can be deleted by Tenant A
    still_a = client.get(f"/v1/public-tools/artifacts/{aid}", headers=auth_a)
    assert still_a.status_code == 200
    assert still_a.json()["title"] == "Confidential Coral Script"

    deleted = client.delete(f"/v1/public-tools/artifacts/{aid}", headers=auth_a)
    assert deleted.status_code == 200
    assert deleted.json() == {"artifact_id": aid, "deleted": True}
    assert client.get(f"/v1/public-tools/artifacts/{aid}", headers=auth_a).status_code == 404
