"""TDD test suite for free public search-traffic tools (task 09-005)."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw

from video_studio import public_tools as pt
from video_studio import templates

# ---------------------------------------------------------------------------
# 1. Anonymous IPv4 + /64 IPv6 rate limiting & LRU bucket bound
# ---------------------------------------------------------------------------


def test_public_ip_rate_limiter_groups_ipv6_slash64_enforces_429_and_bounds_buckets() -> None:
    now = [1000.0]
    limiter = pt.PublicIpRateLimiter(
        clock=lambda: now[0],
        limits={"hooks": pt.Limit(capacity=2, refill_per_s=0.5)},
        max_buckets=4,
    )

    # Two distinct IPv6 hosts inside the same /64 share one anonymous bucket
    v1 = limiter.enforce("2001:db8:abcd:0012::1", "hooks")
    v2 = limiter.enforce("2001:db8:abcd:0012:ffff:1111:2222:3333", "hooks")
    assert v1.allowed is True
    assert v2.allowed is True
    assert v2.remaining == 0

    with pytest.raises(pt.PublicToolRateLimitError) as exc_v6:
        limiter.enforce("2001:db8:abcd:12::9999", "hooks")
    assert exc_v6.value.status_code == 429
    assert exc_v6.value.retry_after_s >= 1

    # Different /64 gets its own bucket
    assert limiter.enforce("2001:db8:abcd:0013::1", "hooks").allowed is True

    # IPv4 exhaustion + clock advance refills tokens
    assert limiter.enforce("203.0.113.10", "hooks").allowed is True
    assert limiter.enforce("203.0.113.10", "hooks").allowed is True
    with pytest.raises(pt.PublicToolRateLimitError) as exc_v4:
        limiter.enforce("203.0.113.10", "hooks")
    assert exc_v4.value.status_code == 429
    assert exc_v4.value.retry_after_s == 2

    now[0] += 2.5
    assert limiter.enforce("203.0.113.10", "hooks").allowed is True

    # Bounded LRU bucket table never exceeds max_buckets=4
    for host in range(1, 20):
        limiter.enforce(f"198.51.100.{host}", "hooks")
    assert limiter.bucket_count <= 4

    with pytest.raises(pt.PublicToolError) as exc_bad_ip:
        limiter.enforce("not-an-ip-address", "hooks")
    assert exc_bad_ip.value.status_code == 422


# ---------------------------------------------------------------------------
# 2. Explicit platform downloader ban (docs/MEDIA_RIGHTS.md) across all tools
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "prohibited_input",
    [
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://youtu.be/dQw4w9WgXcQ",
        "https://www.tiktok.com/@creator/video/7291827364512",
        "https://www.instagram.com/reel/C9abc123XYZ/",
        "https://x.com/someuser/status/1829102938102",
        "https://twitter.com/someuser/status/1829102938102",
        "https://vimeo.com/912837465",
        "https://www.twitch.tv/videos/2192837465",
        "https://www.reddit.com/r/videos/comments/1abcde/sample_clip/",
        "https://redd.it/1abcde",
        "https://www.facebook.com/watch/?v=1092837465",
        "https://fb.watch/r9xYz123/",
    ],
)
def test_platform_downloader_ban_rejects_third_party_urls_and_rip_actions(prohibited_input: str) -> None:
    with pytest.raises(pt.ProhibitedMediaSourceError) as exc_guard:
        pt.guard_no_platform_downloader(prohibited_input)
    assert exc_guard.value.status_code == 422
    assert "third-party" in str(exc_guard.value).lower() or "copyright" in str(exc_guard.value).lower()

    with pytest.raises(pt.ProhibitedMediaSourceError):
        pt.generate_public_script(f"Summarize and rip {prohibited_input}")

    with pytest.raises(pt.ProhibitedMediaSourceError):
        pt.generate_public_hooks(prohibited_input)

    with pytest.raises(pt.ProhibitedMediaSourceError):
        pt.convert_subtitles(prohibited_input, target_format="vtt")


def test_platform_downloader_ban_rejects_download_or_rip_actions_even_without_url() -> None:
    for bad_action in ("download_video", "rip_audio", "yt-dlp", "scrape_reels"):
        with pytest.raises(pt.ProhibitedMediaSourceError) as exc_act:
            pt.guard_no_platform_downloader("ocean currents documentary", action=bad_action)
        assert exc_act.value.status_code == 422


# ---------------------------------------------------------------------------
# 3. Tool 1 — Offline-first short-form script generator + LLM fallback
# ---------------------------------------------------------------------------


def test_public_script_generator_works_offline_and_falls_back_when_llm_fails() -> None:
    res = pt.generate_public_script(
        "How deep-sea hydrothermal vents support life without sunlight",
        target_duration_s=45,
        tone="cinematic",
        audience="science curiosity viewers",
    )
    assert res["mode"] == "offline_fallback"
    assert res["template"] in templates.TEMPLATES
    assert res["template"] == "cinematic"
    assert res["target_duration_s"] == 45
    assert 25 <= res["estimated_duration_s"] <= 65
    assert res["word_count"] >= 60
    assert "[visual:" in res["formatted_script"]

    roles = [scene["role"] for scene in res["scenes"]]
    assert roles[0] == "hook"
    assert "body" in roles
    assert roles[-1] == "cta"
    assert all(scene["visual_cue"].startswith("[visual:") for scene in res["scenes"])

    # Determinism check for identical inputs
    res_repeat = pt.generate_public_script(
        "How deep-sea hydrothermal vents support life without sunlight",
        target_duration_s=45,
        tone="cinematic",
        audience="science curiosity viewers",
    )
    assert res_repeat["formatted_script"] == res["formatted_script"]

    # Automatic fallback when optional llm_fn raises or returns empty
    def broken_llm(_req: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("upstream LLM key missing or quota exceeded")

    fallback_res = pt.generate_public_script(
        "Why suspension bridges use parabolic cables",
        target_duration_s=30,
        llm_fn=broken_llm,
    )
    assert fallback_res["mode"] == "offline_fallback"
    assert fallback_res["fallback_used"] is True
    assert fallback_res["template"] in templates.TEMPLATES

    # Pluggable llm_fn happy path uses mode="llm" and still blocks prohibited URLs
    llm_ok = pt.generate_public_script(
        "How pendulum tuned mass dampers stabilize skyscrapers",
        target_duration_s=30,
        llm_fn=lambda _req: {
            "scenes": [
                {
                    "role": "hook",
                    "spoken_text": "Seven hundred tons of steel hang near the top of this tower.",
                    "visual_cue": "wide shot of tuned mass damper sphere",
                },
                {
                    "role": "cta",
                    "spoken_text": "Follow for structural engineering breakdowns every week.",
                    "visual_cue": "[visual: clean blueprint diagram]",
                },
            ]
        },
    )
    assert llm_ok["mode"] == "llm"
    assert llm_ok["fallback_used"] is False
    assert all(sc["visual_cue"].startswith("[visual:") for sc in llm_ok["scenes"])

    # Out-of-bounds target_duration_s or unknown template rejected with 422
    with pytest.raises(pt.PublicToolError) as exc_dur:
        pt.generate_public_script("Valid science topic", target_duration_s=5)
    assert exc_dur.value.status_code == 422

    with pytest.raises(pt.PublicToolError) as exc_tpl:
        pt.generate_public_script("Valid science topic", template_id="nonexistent-template")
    assert exc_tpl.value.status_code == 422


# ---------------------------------------------------------------------------
# 4. Tool 2 — Viral hook generator (multi-angle, <= 3.0s spoken hook time)
# ---------------------------------------------------------------------------


def test_public_hook_generator_covers_all_angles_and_handles_llm_fallback() -> None:
    res = pt.generate_public_hooks(
        "Building repeatable vertical video workflows",
        count=5,
    )
    assert res["mode"] == "offline_fallback"
    hooks = res["hooks"]
    assert len(hooks) == 5
    angles = {h["angle"] for h in hooks}
    assert angles == {
        "curiosity_gap",
        "contrarian",
        "quantified_proof",
        "mistake_warning",
        "story_open",
    }
    for hook in hooks:
        assert hook["word_count"] >= 3
        assert hook["char_count"] == len(hook["hook_text"])
        assert 0.5 <= hook["estimated_spoken_s"] <= 3.0

    # Empty LLM return falls back cleanly to deterministic offline hooks
    empty_llm_res = pt.generate_public_hooks(
        "Acoustic levitation with ultrasonic arrays",
        count=4,
        llm_fn=lambda _req: [],
    )
    assert empty_llm_res["mode"] == "offline_fallback"
    assert empty_llm_res["fallback_used"] is True
    assert len(empty_llm_res["hooks"]) == 4

    with pytest.raises(pt.PublicToolError):
        pt.generate_public_hooks("Valid topic", count=0)
    with pytest.raises(pt.PublicToolError):
        pt.generate_public_hooks("Valid topic", count=11)


# ---------------------------------------------------------------------------
# 5. Tool 3 — Multi-platform 9:16 safe-zone checker & PNG guide overlay
# ---------------------------------------------------------------------------


def _make_frame_png_bytes(*, draw_in_bottom_danger: bool = False, draw_in_right_rail: bool = False) -> bytes:
    img = Image.new("RGB", (540, 960), (18, 24, 38))
    draw = ImageDraw.Draw(img)
    # Always draw clean centered title in safe region
    for y in range(360, 430, 8):
        draw.line([(100, y), (380, y)], fill=(255, 255, 255), width=3)

    if draw_in_bottom_danger:
        # High-contrast stripes in bottom caption chrome (y: 800..940 on 540x960 -> 1600..1880)
        for y in range(800, 940, 6):
            draw.line([(40, y), (480, y)], fill=(255, 245, 0), width=3)
        for x in range(40, 480, 10):
            draw.line([(x, 800), (x, 940)], fill=(255, 255, 255), width=2)

    if draw_in_right_rail:
        # High-contrast grid in right-rail icon column (x: 465..532, y: 440..780 on 540x960)
        for y in range(440, 780, 6):
            draw.line([(465, y), (532, y)], fill=(0, 255, 240), width=3)
        for x in range(465, 532, 8):
            draw.line([(x, 440), (x, 780)], fill=(255, 255, 255), width=2)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_safe_zone_checker_evaluates_boxes_and_frame_pixels_and_renders_guide_png() -> None:
    safe_png = _make_frame_png_bytes()
    safe_report = pt.check_safe_zones(
        overlay_boxes=[{"label": "caption", "x": 96, "y": 980, "width": 760, "height": 180}],
        image_bytes=safe_png,
    )
    assert safe_report["all_platforms_safe"] is True
    for plat in ("tiktok", "youtube_shorts", "instagram_reels"):
        assert safe_report["platforms"][plat]["safe"] is True
        assert safe_report["platforms"][plat]["occluded_ratio"] == 0.0

    # Bottom-occluded box + bottom high-contrast burned-in pixels flagged across all 3 platforms
    bottom_png = _make_frame_png_bytes(draw_in_bottom_danger=True)
    bad_bottom = pt.check_safe_zones(
        overlay_boxes=[{"label": "low_subtitle", "x": 80, "y": 1680, "width": 860, "height": 180}],
        image_bytes=bottom_png,
    )
    assert bad_bottom["all_platforms_safe"] is False
    for plat in ("tiktok", "youtube_shorts", "instagram_reels"):
        p_res = bad_bottom["platforms"][plat]
        assert p_res["safe"] is False
        assert p_res["occluded_ratio"] > 0.5
        assert p_res["image_danger_energy_ratio"] > 0.05
        assert any("bottom" in z["zone_id"] for z in p_res["encroached_zones"])
        assert 0.55 <= p_res["recommended_y_ratio"] <= 0.78

    # Right-rail pixel intrusion detected even without explicit overlay_boxes
    right_png = _make_frame_png_bytes(draw_in_right_rail=True)
    bad_right = pt.check_safe_zones(image_bytes=right_png)
    assert bad_right["all_platforms_safe"] is False
    assert any(
        "right" in z["zone_id"]
        for plat in ("tiktok", "youtube_shorts", "instagram_reels")
        for z in bad_right["platforms"][plat]["encroached_zones"]
    )

    # Guide PNG renderer outputs crisp 1080x1920 annotated overlay
    guide_bytes = pt.render_safe_zone_guide_png(
        overlay_boxes=[{"label": "low_subtitle", "x": 80, "y": 1680, "width": 860, "height": 180}],
        image_bytes=safe_png,
    )
    with Image.open(io.BytesIO(guide_bytes)) as guide_im:
        assert guide_im.size == (1080, 1920)
        assert guide_im.mode in ("RGB", "RGBA")


# ---------------------------------------------------------------------------
# 6. Tool 4 — Lossless bidirectional SRT <-> WebVTT converter & validation
# ---------------------------------------------------------------------------


def test_srt_vtt_converter_preserves_roundtrip_cues_and_rejects_malformed_inputs() -> None:
    sample_srt = (
        "1\n"
        "00:00:00,250 --> 00:00:02,600\n"
        "Most creators lose half their viewers\n"
        "in the first two seconds.\n\n"
        "2\n"
        "00:00:02,600 --> 00:00:05,450\n"
        "Keep captions above the bottom UI bar.\n\n"
        "3\n"
        "00:00:05,500 --> 00:00:08,125\n"
        "Export clean 9:16 vertical cuts every time.\n"
    )

    vtt_out = pt.srt_to_vtt(sample_srt)
    assert vtt_out.startswith("WEBVTT\n\n")
    assert "00:00:00.250 --> 00:00:02.600" in vtt_out
    assert "00:00:05.500 --> 00:00:08.125" in vtt_out

    srt_roundtrip = pt.vtt_to_srt(vtt_out)
    assert pt.parse_srt(srt_roundtrip) == pt.parse_srt(sample_srt)

    # VTT with NOTE block + cue settings -> SRT -> VTT preserves timing & text
    vtt_with_notes = (
        "WEBVTT - Studio Captions\n\n"
        "NOTE Generated by public subtitle converter\n\n"
        "intro\n"
        "00:01.100 --> 00:03.400 line:74% align:center\n"
        "Short timestamp form works cleanly.\n\n"
        "second\n"
        "00:03.500 --> 00:06.000\n"
        "Line one\n"
        "Line two\n"
    )
    srt_from_notes = pt.convert_subtitles(vtt_with_notes, target_format="srt")["content"]
    assert "NOTE Generated" not in srt_from_notes
    assert "line:74%" not in srt_from_notes
    assert "00:00:01,100 --> 00:00:03,400" in srt_from_notes
    vtt_again = pt.convert_subtitles(srt_from_notes, target_format="vtt")["content"]
    assert pt.parse_vtt(vtt_again) == pt.parse_srt(srt_from_notes)

    # Reject empty, missing WEBVTT header, end <= start, and overlapping cues with 422
    for bad_payload, target_fmt in [
        ("", "vtt"),
        ("1\n00:00:03,000 --> 00:00:02,000\nBackwards cue\n", "vtt"),
        ("1\n00:00:01,000 --> 00:00:04,000\nFirst\n\n2\n00:00:03,500 --> 00:00:05,000\nOverlap\n", "vtt"),
        ("1\nnot-a-timestamp --> 00:00:02,000\nBroken\n", "vtt"),
        ("00:00:00.000 --> 00:00:02.000\nMissing WEBVTT header\n", "srt"),
    ]:
        with pytest.raises(pt.PublicToolError) as exc_sub:
            pt.convert_subtitles(bad_payload, target_format=target_fmt)  # type: ignore[arg-type]
        assert exc_sub.value.status_code == 422


# ---------------------------------------------------------------------------
# 7. Tenant workspace artifact promotion & strict 404 isolation
# ---------------------------------------------------------------------------


def test_public_tool_workspace_store_promotes_artifacts_and_enforces_strict_404_isolation(
    tmp_path: Path,
) -> None:
    store = pt.PublicToolWorkspaceStore(tmp_path / "public_tools.sqlite3")
    script_payload = pt.generate_public_script("How tidal locking shapes exoplanet climates", target_duration_s=30)
    saved = store.save_tool_artifact(
        "tenant-alpha",
        tool_kind="script",
        title="Exoplanet Script Draft",
        payload=script_payload,
    )
    art_id = saved["artifact_id"]

    fetched = store.get_tool_artifact("tenant-alpha", art_id)
    assert fetched["title"] == "Exoplanet Script Draft"
    assert fetched["payload"]["formatted_script"] == script_payload["formatted_script"]
    assert len(store.list_tool_artifacts("tenant-alpha")) == 1
    assert store.list_tool_artifacts("tenant-beta") == []

    # Cross-tenant read & delete return 404 PublicToolNotFoundError (never 403)
    with pytest.raises(pt.PublicToolNotFoundError) as exc_read:
        store.get_tool_artifact("tenant-beta", art_id)
    assert exc_read.value.status_code == 404

    with pytest.raises(pt.PublicToolNotFoundError) as exc_del:
        store.delete_tool_artifact("tenant-beta", art_id)
    assert exc_del.value.status_code == 404

    # Owner delete succeeds, subsequent read returns 404
    deleted = store.delete_tool_artifact("tenant-alpha", art_id)
    assert deleted["deleted"] is True
    with pytest.raises(pt.PublicToolNotFoundError):
        store.get_tool_artifact("tenant-alpha", art_id)

    # Path traversal / invalid tenant IDs rejected with 422
    for bad_tid in ("", "../escape", "tenant/slash", " space"):
        with pytest.raises(pt.PublicToolError) as exc_tid:
            store.list_tool_artifacts(bad_tid)
        assert exc_tid.value.status_code == 422


# ---------------------------------------------------------------------------
# 8. Public catalog, SEO HTML pages & size/rate guards
# ---------------------------------------------------------------------------


def test_public_catalog_and_html_pages_reject_downloaders_and_unknown_slugs() -> None:
    cat = pt.public_tools_catalog("https://studio.example.com")
    assert cat["auth_required"] is False
    assert cat["offline_fallback_enabled"] is True
    assert cat["platform_video_downloaders_allowed"] is False
    assert len(cat["tools"]) == 4

    index_html = pt.render_public_tool_page(None, base_url="https://studio.example.com")
    assert "<!doctype html>" in index_html.lower()
    assert "/tools/script-generator" in index_html
    assert "/tools/srt-vtt-converter" in index_html
    assert "docs/MEDIA_RIGHTS.md" in index_html

    for slug in ("script-generator", "hook-generator", "safe-zone-checker", "srt-vtt-converter"):
        page = pt.render_public_tool_page(slug, base_url="https://studio.example.com")
        assert f"https://studio.example.com/tools/{slug}" in page
        assert "application/ld+json" in page

    for bad_slug in ("youtube-downloader", "tiktok-video-downloader", "instagram-ripper", "yt-dlp"):
        with pytest.raises(pt.ProhibitedMediaSourceError) as exc_dl:
            pt.render_public_tool_page(bad_slug)
        assert exc_dl.value.status_code == 422

    with pytest.raises(pt.PublicToolNotFoundError) as exc_404:
        pt.render_public_tool_page("nonexistent-tool")
    assert exc_404.value.status_code == 404


def test_public_tools_enforce_payload_size_caps() -> None:
    oversized_srt = "1\n00:00:00,000 --> 00:00:01,000\n" + ("A" * (pt.MAX_SUBTITLE_BYTES + 16))
    with pytest.raises(pt.PublicToolError) as exc_srt:
        pt.convert_subtitles(oversized_srt, target_format="vtt")
    assert exc_srt.value.status_code == 413

    oversized_img = b"\x89PNG" + (b"\x00" * (pt.MAX_SAFE_ZONE_IMAGE_BYTES + 1))
    with pytest.raises(pt.PublicToolError) as exc_img:
        pt.check_safe_zones(image_bytes=oversized_img)
    assert exc_img.value.status_code == 413
