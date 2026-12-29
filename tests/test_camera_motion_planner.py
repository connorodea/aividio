"""Tests for pure-math Ken Burns camera trajectory, subpixel PIL parallax, and zoompan planner."""

from __future__ import annotations

import ast
import contextlib
import math
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from video_studio.camera_motion_planner import (
    MAX_SOURCE_PIXELS,
    CameraMotionConflictError,
    CameraMotionNotFoundError,
    CameraMotionStore,
    CameraMotionValidationError,
    CubicBezierControlPoints,
    ParallaxLayer,
    build_jitter_free_zoompan_args,
    evaluate_easing,
    load_source_image_safe,
    plan_camera_trajectory,
    render_ken_burns_frame,
    render_parallax_layers_frame,
    solve_cubic_bezier,
    verify_camera_motion_receipt,
)


def _subpixel_luminance_centroid(img: Image.Image) -> tuple[float, float]:
    """Compute intensity-weighted (cx, cy) centroid from raw RGB bytes without deprecated getdata()."""
    rgb = img.convert("RGB")
    width, height = rgb.size
    raw = rgb.tobytes()
    total_mass = 0.0
    sum_x = 0.0
    sum_y = 0.0
    stride = width * 3
    for y in range(height):
        row_offset = y * stride
        for x in range(width):
            idx = row_offset + x * 3
            lum = 0.299 * raw[idx] + 0.587 * raw[idx + 1] + 0.114 * raw[idx + 2]
            # Threshold above dark background floor so centroid tracks the bright spot cleanly
            weight = max(0.0, lum - 20.0)
            if weight > 0.0:
                total_mass += weight
                sum_x += x * weight
                sum_y += y * weight
    assert total_mass > 0.0
    return (sum_x / total_mass, sum_y / total_mass)


def test_plan_camera_trajectory_presets_easing_aspect_bounds_and_velocity_guard() -> None:
    presets = (
        "slow_push_in",
        "slow_pull_out",
        "pan_left_to_right",
        "pan_right_to_left",
        "diagonal_reveal",
        "focal_point_lock",
    )
    bezier = CubicBezierControlPoints(x1=0.25, y1=0.10, x2=0.25, y2=1.00)

    # Verify monotonic easing curves across [0, 1]
    samples = [i / 50.0 for i in range(51)]
    for easing_name in ("ease_in_out_cubic", "ease_out_quint", "cubic_bezier"):
        vals = [evaluate_easing(t, easing_name, bezier=bezier) for t in samples]
        assert vals[0] == pytest.approx(0.0, abs=1e-12)
        assert vals[-1] == pytest.approx(1.0, abs=1e-12)
        for prev_v, curr_v in zip(vals, vals[1:], strict=False):
            assert curr_v >= prev_v - 1e-12

    # Verify Newton + bisection solver even on steep/flat zero-slope inflection control points
    extreme_vals = [solve_cubic_bezier(t, 1.0, 0.0, 0.0, 1.0) for t in samples]
    for prev_v, curr_v in zip(extreme_vals, extreme_vals[1:], strict=False):
        assert curr_v >= prev_v - 1e-12

    for aspect_label, expected_ratio, expected_out in (
        ("9:16", 9.0 / 16.0, (1080, 1920)),
        ("16:9", 16.0 / 9.0, (1920, 1080)),
    ):
        for idx, preset in enumerate(presets):
            easing_choice = ("ease_in_out_cubic", "ease_out_quint", "cubic_bezier")[idx % 3]
            # Use an extreme near-corner focal target on focal_point_lock to stress safe-box clamping
            focal = (0.99, 0.01) if preset == "focal_point_lock" else (0.62, 0.38)
            plan = plan_camera_trajectory(
                source_width=2400,
                source_height=3200,
                target_aspect=aspect_label,
                fps=30,
                total_frames=90,
                preset=preset,
                easing=easing_choice,
                bezier_points=bezier if easing_choice == "cubic_bezier" else None,
                focal_point=focal,
                max_px_per_sec=1800.0,
            )
            assert (plan.output_width, plan.output_height) == expected_out
            assert len(plan.frames) == 90
            assert plan.peak_px_per_sec <= 1800.0

            for expected_idx, frame in enumerate(plan.frames):
                assert frame.frame_index == expected_idx
                assert abs((frame.crop_w / frame.crop_h) - expected_ratio) <= 1e-9
                assert 0.0 <= frame.crop_x0
                assert frame.crop_x0 + frame.crop_w <= 2400.0
                assert 0.0 <= frame.crop_y0
                assert frame.crop_y0 + frame.crop_h <= 3200.0
                assert math.isclose(
                    frame.center_x,
                    frame.crop_x0 + 0.5 * frame.crop_w,
                    abs_tol=1e-9,
                )
                assert math.isclose(
                    frame.center_y,
                    frame.crop_y0 + 0.5 * frame.crop_h,
                    abs_tol=1e-9,
                )

    # Velocity guard: whip-pan across wide 4000px image in 8 frames at 60fps exceeds 400 px/s
    with pytest.raises(CameraMotionValidationError) as whip_exc:
        plan_camera_trajectory(
            source_width=4000,
            source_height=2250,
            target_aspect="9:16",
            fps=60,
            total_frames=8,
            preset="pan_left_to_right",
            start_zoom=1.5,
            end_zoom=1.5,
            max_px_per_sec=400.0,
        )
    assert whip_exc.value.status_code == 422

    # Invalid fps, zoom bounds, decompression-bomb (> 36_000_000 px), and non-monotonic bezier -> 422
    with pytest.raises(CameraMotionValidationError) as fps_exc:
        plan_camera_trajectory(source_width=1920, source_height=1080, fps=15, total_frames=30)
    assert fps_exc.value.status_code == 422

    with pytest.raises(CameraMotionValidationError) as zoom_exc:
        plan_camera_trajectory(
            source_width=1920,
            source_height=1080,
            fps=30,
            total_frames=30,
            start_zoom=0.85,
            end_zoom=1.10,
        )
    assert zoom_exc.value.status_code == 422

    assert MAX_SOURCE_PIXELS == 36_000_000
    with pytest.raises(CameraMotionValidationError) as bomb_exc:
        plan_camera_trajectory(source_width=6100, source_height=6000, fps=30, total_frames=30)
    assert bomb_exc.value.status_code == 422

    with pytest.raises(CameraMotionValidationError):
        solve_cubic_bezier(0.5, 0.3, 1.4, 0.7, 0.9)


def test_subpixel_pil_ken_burns_smooth_centroid_and_25d_rgba_parallax_compositor() -> None:
    # Build a synthetic soft-edged bright beacon off-center so a slow 1.00 -> 1.12 push-in
    # moves the beacon smoothly outward in output coordinates on EVERY single frame without
    # integer-crop staircase plateaus.
    src_w, src_h = 540, 960
    src = Image.new("RGB", (src_w, src_h), (8, 10, 14))
    draw = ImageDraw.Draw(src)
    beacon_cx, beacon_cy = 390, 690
    for radius in range(28, 0, -1):
        val = int(40 + (215 * (29 - radius)) / 28)
        draw.ellipse(
            (beacon_cx - radius, beacon_cy - radius, beacon_cx + radius, beacon_cy + radius),
            fill=(val, val, val),
        )

    plan = plan_camera_trajectory(
        source_width=src_w,
        source_height=src_h,
        target_aspect="9:16",
        fps=30,
        total_frames=25,
        preset="slow_push_in",
        start_zoom=1.00,
        end_zoom=1.12,
        focal_point=(0.5, 0.5),
        easing="ease_in_out_cubic",
    )

    centroids: list[tuple[float, float]] = []
    int_crop_centroids: list[tuple[float, float]] = []
    for kf in plan.frames:
        rendered = render_ken_burns_frame(src, kf, output_size=(270, 480))
        assert rendered.size == (270, 480)
        centroids.append(_subpixel_luminance_centroid(rendered))

        int_box = (
            round(kf.crop_x0),
            round(kf.crop_y0),
            round(kf.crop_x0 + kf.crop_w),
            round(kf.crop_y0 + kf.crop_h),
        )
        int_rendered = src.crop(int_box).resize((270, 480), resample=Image.Resampling.BICUBIC)
        int_crop_centroids.append(_subpixel_luminance_centroid(int_rendered))

    # As camera zooms into (0.5, 0.5), off-center beacon at (0.722, 0.719) moves strictly
    # outward (+x, +y) on every consecutive step with zero integer-step staircase plateaus,
    # whereas naive integer-box crop() stalls on staircase plateaus.
    radial_dists = [math.hypot(cx - 135.0, cy - 240.0) for cx, cy in centroids]
    deltas = [curr - prev for prev, curr in zip(radial_dists, radial_dists[1:], strict=False)]
    assert all(delta > 1e-4 for delta in deltas), f"Expected strictly positive subpixel steps, got {deltas}"

    int_radial = [math.hypot(cx - 135.0, cy - 240.0) for cx, cy in int_crop_centroids]
    int_deltas = [abs(curr - prev) for prev, curr in zip(int_radial, int_radial[1:], strict=False)]
    assert any(d == 0.0 for d in int_deltas), "Integer crop() exhibits zero-motion staircase plateaus"

    # Now test 3-plane 2.5D RGBA parallax compositor (depth_z = 0.0, 0.5, 1.0)
    bg_img = Image.new("RGBA", (640, 960), (24, 36, 58, 255))
    bg_draw = ImageDraw.Draw(bg_img)
    bg_draw.rectangle((300, 120, 340, 160), fill=(240, 80, 80, 255))

    mid_img = Image.new("RGBA", (640, 960), (0, 0, 0, 0))
    mid_draw = ImageDraw.Draw(mid_img)
    mid_draw.rectangle((300, 420, 340, 460), fill=(80, 240, 120, 255))

    fg_img = Image.new("RGBA", (640, 960), (0, 0, 0, 0))
    fg_draw = ImageDraw.Draw(fg_img)
    fg_draw.rectangle((300, 720, 340, 760), fill=(90, 150, 255, 255))

    layers = [
        ParallaxLayer(layer_id="fg_card", image=fg_img, depth_z=1.0),
        ParallaxLayer(layer_id="bg_sky", image=bg_img, depth_z=0.0),
        ParallaxLayer(layer_id="mid_hill", image=mid_img, depth_z=0.5),
    ]

    pan_plan = plan_camera_trajectory(
        source_width=640,
        source_height=960,
        target_aspect="9:16",
        fps=30,
        total_frames=20,
        preset="pan_left_to_right",
        start_zoom=1.16,
        end_zoom=1.16,
    )
    frame_start = render_parallax_layers_frame(layers, pan_plan.frames[0], output_size=(180, 320))
    frame_end = render_parallax_layers_frame(layers, pan_plan.frames[-1], output_size=(180, 320))

    # Zero transparent seam gaps anywhere on either composited RGBA output
    assert frame_start.mode == "RGBA"
    assert frame_start.getchannel("A").getextrema() == (255, 255)
    assert frame_end.getchannel("A").getextrema() == (255, 255)

    # Verify border pixels match background blue (24, 36, 58) with zero black (0, 0, 0) border bleed
    end_bytes = frame_end.tobytes()
    out_w, out_h = frame_end.size
    for bx in range(out_w):
        top_rgb = tuple(end_bytes[bx * 4 : bx * 4 + 3])
        bot_idx = ((out_h - 1) * out_w + bx) * 4
        bot_rgb = tuple(end_bytes[bot_idx : bot_idx + 3])
        assert top_rgb != (0, 0, 0)
        assert bot_rgb != (0, 0, 0)

    # Measure horizontal marker displacement per band: fg (depth 1.0) > mid (depth 0.5) > bg (depth 0.0)
    def _band_marker_x(img: Image.Image, y0: int, y1: int, channel: int) -> float:
        raw = img.tobytes()
        w, _ = img.size
        weighted_x = 0.0
        mass = 0.0
        for y in range(y0, y1):
            for x in range(w):
                idx = (y * w + x) * 4
                excess = max(0, raw[idx + channel] - 120)
                if excess > 0:
                    weighted_x += x * excess
                    mass += excess
        assert mass > 0.0
        return weighted_x / mass

    bg_shift = abs(_band_marker_x(frame_end, 20, 80, 0) - _band_marker_x(frame_start, 20, 80, 0))
    mid_shift = abs(_band_marker_x(frame_end, 120, 180, 1) - _band_marker_x(frame_start, 120, 180, 1))
    fg_shift = abs(_band_marker_x(frame_end, 215, 280, 2) - _band_marker_x(frame_start, 215, 280, 2))
    assert fg_shift > mid_shift > bg_shift > 0.0

    # Reject <2 or >4 layers or transparent background layer with 422
    with pytest.raises(CameraMotionValidationError):
        render_parallax_layers_frame([layers[1]], pan_plan.frames[0], output_size=(180, 320))
    transparent_bg = Image.new("RGBA", (640, 960), (24, 36, 58, 0))
    with pytest.raises(CameraMotionValidationError):
        render_parallax_layers_frame(
            [
                ParallaxLayer(layer_id="bad_bg", image=transparent_bg, depth_z=0.0),
                ParallaxLayer(layer_id="fg", image=fg_img, depth_z=1.0),
            ],
            pan_plan.frames[0],
            output_size=(180, 320),
        )


def test_jitter_free_ffmpeg_zoompan_args_oversampling_injection_guard_and_live_lavfi() -> None:
    plan = plan_camera_trajectory(
        source_width=1920,
        source_height=1080,
        target_aspect="16:9",
        fps=30,
        total_frames=60,
        preset="slow_push_in",
        easing="ease_in_out_cubic",
    )
    args = build_jitter_free_zoompan_args(plan)
    assert isinstance(args, list)
    assert len(args) == 2
    assert args[0] == "-vf"
    vf_expr = args[1]
    assert "scale=trunc(iw*2):-2" in vf_expr
    assert "zoompan=" in vf_expr
    assert "on/60.0" in vf_expr

    # Reject shell metacharacters, newlines, semicolons, and filter injection with 422
    for malicious in (
        "yuv420p;null",
        "yuv420p\nnull",
        "$(id)",
        "yuv420p,movie=/etc/passwd",
        "yuv420p|cat",
    ):
        with pytest.raises(CameraMotionValidationError) as inj_exc:
            build_jitter_free_zoompan_args(plan, pixel_format=malicious)
        assert inj_exc.value.status_code == 422

    with pytest.raises(CameraMotionValidationError):
        build_jitter_free_zoompan_args(plan, extra_vf_label="null;aevalsrc=0")

    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin is not None:
        probe_cmd = [
            ffmpeg_bin,
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=navy:s=320x180:d=0.1:r=30",
            *args,
            "-frames:v",
            "2",
            "-f",
            "null",
            "-",
        ]
        proc = subprocess.run(probe_cmd, check=False, capture_output=True, text=True, timeout=10.0)  # noqa: S603
        assert proc.returncode == 0, f"ffmpeg rejected zoompan filtergraph: {proc.stderr}"


def test_camera_motion_store_sqlite_wal_hmac_receipt_tenant_isolation_and_symlink_guards(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "camera_motion.sqlite3"
    raw_hmac_material = b"camera-motion-hmac-signing-material-32b!"
    store = CameraMotionStore(db_path=db_file, signing_key=raw_hmac_material, key_id="cam-v1")

    # Secret redaction in repr and str
    assert "signing-material" not in repr(store)
    assert "signing-material" not in str(store)
    assert "[REDACTED]" in repr(store)

    pragmas = store.pragmas_snapshot()
    assert str(pragmas["journal_mode"]).lower() == "wal"
    assert int(pragmas["busy_timeout"]) == 5000
    assert int(pragmas["foreign_keys"]) == 1

    plan = plan_camera_trajectory(
        source_width=1600,
        source_height=2400,
        target_aspect="9:16",
        fps=30,
        total_frames=45,
        preset="diagonal_reveal",
        easing="ease_out_quint",
    )

    receipt, replayed = store.save_scene_plan(
        tenant_id="tenant_alpha",
        scene_id="scene_001",
        plan=plan,
        idempotency_key="idem_cam_001",
        created_at_unix=1_780_000_000,
    )
    assert replayed is False
    assert verify_camera_motion_receipt(receipt, signing_key=raw_hmac_material) is True

    # Idempotent replay returns identical receipt with replayed=True
    receipt_replay, replayed_again = store.save_scene_plan(
        tenant_id="tenant_alpha",
        scene_id="scene_001",
        plan=plan,
        idempotency_key="idem_cam_001",
        created_at_unix=1_780_000_999,
    )
    assert replayed_again is True
    assert receipt_replay == receipt

    # Conflicting plan on same scene or idempotency key raises 409
    other_plan = plan_camera_trajectory(
        source_width=1600,
        source_height=2400,
        target_aspect="9:16",
        fps=30,
        total_frames=60,
        preset="slow_pull_out",
    )
    with pytest.raises(CameraMotionConflictError) as conflict_exc:
        store.save_scene_plan(
            tenant_id="tenant_alpha",
            scene_id="scene_001",
            plan=other_plan,
            idempotency_key="idem_cam_002",
        )
    assert conflict_exc.value.status_code == 409

    # Cross-tenant isolation raises 404
    with pytest.raises(CameraMotionNotFoundError) as nf_exc:
        store.get_scene_plan(tenant_id="tenant_bravo", scene_id="scene_001")
    assert nf_exc.value.status_code == 404

    loaded_plan, loaded_receipt = store.get_scene_plan(tenant_id="tenant_alpha", scene_id="scene_001")
    assert loaded_plan.plan_sha256 == plan.plan_sha256
    assert loaded_receipt == receipt

    # Direct receipt tamper raises 422
    tampered_receipt = receipt.model_copy(update={"peak_px_per_sec": receipt.peak_px_per_sec + 5.0})
    with pytest.raises(CameraMotionValidationError) as tamper_exc:
        verify_camera_motion_receipt(tampered_receipt, signing_key=raw_hmac_material)
    assert tamper_exc.value.status_code == 422

    # Underlying SQLite row tamper is caught on get_scene_plan with 422
    with contextlib.closing(sqlite3.connect(db_file)) as conn:
        conn.execute(
            "UPDATE camera_motion_plans SET peak_px_per_sec = peak_px_per_sec + 12.5 WHERE scene_id = ?",
            ("scene_001",),
        )
        conn.commit()
    with pytest.raises(CameraMotionValidationError) as db_tamper_exc:
        store.get_scene_plan(tenant_id="tenant_alpha", scene_id="scene_001")
    assert db_tamper_exc.value.status_code == 422

    # Symlink guards on both DB path and safe image loader -> 422
    symlink_db = tmp_path / "symlink_cam.sqlite3"
    symlink_db.symlink_to(db_file)
    with pytest.raises(CameraMotionValidationError) as sym_db_exc:
        CameraMotionStore(db_path=symlink_db, signing_key=raw_hmac_material)
    assert sym_db_exc.value.status_code == 422

    real_png = tmp_path / "real_frame.png"
    Image.new("RGB", (320, 180), (40, 60, 80)).save(real_png)
    assert load_source_image_safe(real_png).size == (320, 180)

    sym_png = tmp_path / "sym_frame.png"
    sym_png.symlink_to(real_png)
    with pytest.raises(CameraMotionValidationError) as sym_img_exc:
        load_source_image_safe(sym_png)
    assert sym_img_exc.value.status_code == 422


def test_module_ast_and_zero_anim_or_banned_imports() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    module_path = repo_root / "src" / "video_studio" / "camera_motion_planner.py"
    source = module_path.read_text(encoding="utf-8")
    tree = ast.parse(source)

    banned_roots = {
        "cv2",
        "opencv",
        "scenedetect",
        "numpy",
        "scipy",
        "packaging",
        "yaml",
        "defusedxml",
        "sqlalchemy",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported = [node.module]
        else:
            continue
        for mod_name in imported:
            top = mod_name.split(".")[0]
            assert top not in banned_roots, f"Banned import {mod_name}"
            assert "anim" not in mod_name.split("."), f"Forbidden anim import {mod_name}"
            assert mod_name != "video_studio.db", "Forbidden ORM dependency"
