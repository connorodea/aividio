"""Tests for rendered video quality gates, mobile phone viewport HUD/WCAG auditing, and store."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image

from video_studio.quality_auditor import (
    CaptionPlacement,
    QualityAuditNotFoundError,
    QualityAuditPolicy,
    VideoQualityAuditError,
    VideoQualityAuditStore,
    audit_mobile_viewport_readability,
    audit_rendered_video,
    render_mobile_viewport_preview,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_mp4(
    out_path: Path,
    *,
    video_lavfi: str = "testsrc2=size=1080x1920:rate=30:duration=2.0",
    audio_lavfi: str = "sine=frequency=440:sample_rate=44100:duration=2.0",
    audio_filter: str = "volume=6dB",
    pix_fmt: str = "yuv420p",
) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        video_lavfi,
        "-f",
        "lavfi",
        "-i",
        audio_lavfi,
        "-af",
        audio_filter,
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        pix_fmt,
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        str(out_path),
    ]
    subprocess.run(cmd, check=True, capture_output=True)
    return out_path


def test_clean_portrait_short_passes_quality_and_renders_mobile_png_previews(tmp_path: Path) -> None:
    mp4 = _make_mp4(tmp_path / "clean_short.mp4")
    safe_caption = CaptionPlacement(
        text="High-contrast mobile safe caption",
        x=120,
        y=920,
        width=840,
        height=140,
        font_px=64,
        text_rgb=(255, 255, 255),
        stroke_or_bg_rgb=(16, 18, 24),
    )

    report = audit_rendered_video(
        mp4,
        captions=[safe_caption],
        platforms=("youtube_shorts", "tiktok", "instagram_reels"),
        devices=("iphone_15", "android_compact"),
    )
    assert report.passed is True, f"unexpected blocking reasons: {report.blocking_reasons}"
    assert report.quality_score >= 90.0
    assert report.blocking_reasons == []
    assert report.pixel_format == "yuv420p"
    assert report.black_frame_ratio == 0.0
    assert report.freeze_frame_ratio == 0.0
    assert report.audio_silence_ratio == 0.0
    assert -28.0 <= report.integrated_lufs <= -8.0
    assert report.true_peak_dbtp <= -0.5

    assert len(report.mobile_viewport_results) == 6
    for mv in report.mobile_viewport_results:
        assert mv.passed is True
        assert mv.max_occlusion_ratio == 0.0
        assert mv.min_contrast_ratio >= 4.5
        assert mv.min_mobile_font_px >= 14.0

    iphone_png = tmp_path / "iphone_preview.png"
    android_png = tmp_path / "android_preview.png"
    render_mobile_viewport_preview(
        mp4,
        iphone_png,
        timestamp_s=0.5,
        device_profile="iphone_15",
        platform="tiktok",
        captions=[safe_caption],
    )
    render_mobile_viewport_preview(
        mp4,
        android_png,
        timestamp_s=0.5,
        device_profile="android_compact",
        platform="youtube_shorts",
        captions=[safe_caption],
    )
    with Image.open(iphone_png) as im_ios:
        assert im_ios.format == "PNG"
        assert im_ios.size == (390, 844)
    with Image.open(android_png) as im_and:
        assert im_and.format == "PNG"
        assert im_and.size == (360, 800)


def test_defective_mp4_black_freeze_silent_pixfmt_and_av_drift_caught(tmp_path: Path) -> None:
    # 1. Black screen render
    black_mp4 = _make_mp4(
        tmp_path / "black.mp4",
        video_lavfi="color=c=black:s=1080x1920:r=30:d=1.5",
        audio_lavfi="sine=frequency=440:sample_rate=44100:duration=1.5",
    )
    rep_black = audit_rendered_video(black_mp4)
    assert rep_black.passed is False
    assert rep_black.black_frame_ratio > 0.5
    assert any("black" in r for r in rep_black.blocking_reasons)

    # 2. Stuck / frozen non-black video render
    freeze_mp4 = _make_mp4(
        tmp_path / "freeze.mp4",
        video_lavfi="color=c=navy:s=1080x1920:r=30:d=1.5",
        audio_lavfi="sine=frequency=440:sample_rate=44100:duration=1.5",
    )
    rep_freeze = audit_rendered_video(freeze_mp4)
    assert rep_freeze.passed is False
    assert rep_freeze.freeze_frame_ratio > 0.5
    assert any("freeze" in r for r in rep_freeze.blocking_reasons)

    # 3. Muted / silent narration render
    silent_mp4 = _make_mp4(
        tmp_path / "silent.mp4",
        video_lavfi="testsrc2=size=1080x1920:rate=30:duration=1.5",
        audio_lavfi="anullsrc=r=44100:cl=mono:d=1.5",
        audio_filter="anull",
    )
    rep_silent = audit_rendered_video(silent_mp4)
    assert rep_silent.passed is False
    assert rep_silent.audio_silence_ratio > 0.8
    assert any("silence" in r or "loudness" in r for r in rep_silent.blocking_reasons)

    # 4. Mobile-incompatible yuv444p pixel format
    yuv444_mp4 = _make_mp4(
        tmp_path / "yuv444.mp4",
        video_lavfi="testsrc2=size=1080x1920:rate=30:duration=1.2",
        audio_lavfi="sine=frequency=440:sample_rate=44100:duration=1.2",
        pix_fmt="yuv444p",
    )
    rep_pix = audit_rendered_video(yuv444_mp4)
    assert rep_pix.passed is False
    assert rep_pix.pixel_format == "yuv444p"
    assert any("yuv420p" in r or "pixel_format" in r for r in rep_pix.blocking_reasons)

    # 5. A/V stream duration drift (2.0s video vs 1.0s audio without -shortest)
    drift_mp4 = _make_mp4(
        tmp_path / "drift.mp4",
        video_lavfi="testsrc2=size=1080x1920:rate=30:duration=2.0",
        audio_lavfi="sine=frequency=440:sample_rate=44100:duration=1.0",
    )
    rep_drift = audit_rendered_video(drift_mp4)
    assert rep_drift.passed is False
    assert rep_drift.av_drift_seconds >= 0.7
    assert any("drift" in r for r in rep_drift.blocking_reasons)


def test_mobile_viewport_hud_occlusion_wcag_contrast_and_font_size_gates(tmp_path: Path) -> None:
    white_mp4 = _make_mp4(
        tmp_path / "white_bg.mp4",
        video_lavfi="color=c=white:s=1080x1920:r=30:d=1.0",
        audio_lavfi="sine=frequency=440:sample_rate=44100:duration=1.0",
    )
    policy = QualityAuditPolicy()

    # 1. Bottom drawer HUD overlap (y=1750 overlaps TikTok/Shorts title drawer)
    bottom_res = audit_mobile_viewport_readability(
        white_mp4,
        captions=[
            CaptionPlacement(
                text="Occluded by bottom drawer",
                x=120,
                y=1750,
                width=700,
                height=130,
                font_px=60,
                text_rgb=(255, 255, 255),
                stroke_or_bg_rgb=(0, 0, 0),
            )
        ],
        device_profile="iphone_15",
        platform="tiktok",
        policy=policy,
    )
    assert bottom_res.passed is False
    assert bottom_res.max_occlusion_ratio > 0.0

    # 2. Right engagement action-rail overlap (x=930 overlaps right icon column)
    rail_res = audit_mobile_viewport_readability(
        white_mp4,
        captions=[
            CaptionPlacement(
                text="Hits like/share rail",
                x=930,
                y=900,
                width=140,
                height=140,
                font_px=60,
                text_rgb=(255, 255, 255),
                stroke_or_bg_rgb=(0, 0, 0),
            )
        ],
        device_profile="iphone_15",
        platform="instagram_reels",
        policy=policy,
    )
    assert rail_res.passed is False
    assert rail_res.max_occlusion_ratio > 0.0

    # 3. Low WCAG 2.1 contrast: pale gray text on white frame with no pill/stroke background
    contrast_res = audit_mobile_viewport_readability(
        white_mp4,
        captions=[
            CaptionPlacement(
                text="Unreadable light gray on white",
                x=120,
                y=900,
                width=700,
                height=120,
                font_px=60,
                text_rgb=(230, 230, 230),
                stroke_or_bg_rgb=None,
            )
        ],
        device_profile="android_compact",
        platform="youtube_shorts",
        policy=policy,
    )
    assert contrast_res.passed is False
    assert contrast_res.min_contrast_ratio < 4.5

    # 4. Tiny font (24px on 1080w -> 8.0 CSS px on 360x800 Android < 14.0 min)
    tiny_font_res = audit_mobile_viewport_readability(
        white_mp4,
        captions=[
            CaptionPlacement(
                text="Microscopic text",
                x=120,
                y=900,
                width=700,
                height=100,
                font_px=24,
                text_rgb=(255, 255, 255),
                stroke_or_bg_rgb=(0, 0, 0),
            )
        ],
        device_profile="android_compact",
        platform="youtube_shorts",
        policy=policy,
    )
    assert tiny_font_res.passed is False
    assert tiny_font_res.min_mobile_font_px == pytest.approx(8.0)


def test_symlink_guards_store_scope_404_and_ast_hygiene(tmp_path: Path) -> None:
    real_mp4 = _make_mp4(
        tmp_path / "real.mp4",
        video_lavfi="testsrc2=size=1080x1920:rate=30:duration=1.0",
        audio_lavfi="sine=frequency=440:sample_rate=44100:duration=1.0",
    )
    sym_mp4 = tmp_path / "sym.mp4"
    sym_mp4.symlink_to(real_mp4)

    with pytest.raises(VideoQualityAuditError) as sym_in_exc:
        audit_rendered_video(sym_mp4)
    assert sym_in_exc.value.status_code == 422

    sym_png = tmp_path / "sym_out.png"
    target_png = tmp_path / "target.png"
    target_png.write_bytes(b"placeholder")
    sym_png.symlink_to(target_png)
    with pytest.raises(VideoQualityAuditError) as sym_out_exc:
        render_mobile_viewport_preview(real_mp4, sym_png)
    assert sym_out_exc.value.status_code == 422

    report = audit_rendered_video(real_mp4)
    store = VideoQualityAuditStore(tmp_path / "quality_audits.sqlite3")
    store.save_report(report, scope_id="tenant-a")
    loaded = store.get_report(report.audit_id, scope_id="tenant-a")
    assert loaded.audit_id == report.audit_id
    assert loaded.passed is True

    with pytest.raises(QualityAuditNotFoundError) as wrong_get:
        store.get_report(report.audit_id, scope_id="tenant-b")
    assert wrong_get.value.status_code == 404

    with pytest.raises(QualityAuditNotFoundError) as wrong_del:
        store.delete_report(report.audit_id, scope_id="tenant-b")
    assert wrong_del.value.status_code == 404

    # AST import guard (Python 3.13 stdlib + pydantic + PIL ONLY; zero cv2/opencv/scenedetect!)
    mod_path = REPO_ROOT / "src" / "video_studio" / "quality_auditor.py"
    mod_src = mod_path.read_text(encoding="utf-8")
    tree = ast.parse(mod_src)
    allowed_third_party = {"pydantic", "PIL"}
    banned_roots = {"cv2", "opencv", "scenedetect", "sqlalchemy", "yaml"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root not in banned_roots
                assert root in sys.stdlib_module_names or root in allowed_third_party
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".")[0]
            assert root not in banned_roots
            assert root in sys.stdlib_module_names or root in allowed_third_party

    env_prefix = "".join(("V", "S", "_"))
    assert env_prefix not in mod_src
    assert env_prefix not in Path(__file__).read_text(encoding="utf-8")
