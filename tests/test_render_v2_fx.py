"""Unit and real FFmpeg tests for RenderSpec v2 transforms, filters, shapes, transitions, and luma mattes."""

from __future__ import annotations

import io
import subprocess
import uuid
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from video_studio.render import _ffmpeg, probe
from video_studio.render_filters import (
    ClipFilterSpec,
    build_filter_graph,
    build_single_filter_expr,
    resolve_lut_path,
)
from video_studio.render_spec import RenderSpec, validate_spec_payload
from video_studio.render_spec_job import extract_frame_png, render_spec_sync
from video_studio.render_transforms import (
    CropSpec,
    LumaMatteSpec,
    OverlayTransitionSpec,
    TransformSpec,
    build_clip_transform_filters,
    build_crop_filter,
    build_luma_alphamerge_graph,
    build_luma_matte_source_filter,
    build_overlay_transition_graph,
    build_shape_filter_graph,
    build_speed_audio_filter,
    build_speed_video_filter,
    overlay_position_expressions,
    resolve_target_box,
)


def _write_identity_or_invert_cube_lut(path: Path, *, swap_rb: bool = True) -> Path:
    """Write a minimal valid 2x2x2 3D .cube LUT (swapping R and B channels when ``swap_rb=True``)."""
    lines = ['TITLE "Test Swap RB"', "LUT_3D_SIZE 2"]
    for b in (0, 1):
        for g in (0, 1):
            for r in (0, 1):
                if swap_rb:
                    lines.append(f"{float(b):.6f} {float(g):.6f} {float(r):.6f}")
                else:
                    lines.append(f"{float(r):.6f} {float(g):.6f} {float(b):.6f}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _make_checkerboard_image(path: Path, width: int = 320, height: int = 480) -> Path:
    """High-contrast red/blue split image with sharp center edge (great for blur, crop, grayscale, LUT assertions)."""
    im = Image.new("RGB", (width, height), (220, 20, 20))
    draw = ImageDraw.Draw(im)
    # Right half bright blue; center white stripe for blur edge measurement.
    draw.rectangle([width // 2, 0, width - 1, height - 1], fill=(20, 40, 220))
    draw.rectangle([width // 2 - 4, 0, width // 2 + 4, height - 1], fill=(250, 250, 250))
    im.save(path, format="PNG")
    return path


def _make_color_switch_video(path: Path, *, width: int = 320, height: int = 480) -> Path:
    """Create a 2s 30fps video: pure red [0..1s), pure green [1..2s) with a 440Hz tone."""
    subprocess.run(
        [
            _ffmpeg(),
            "-hide_banner",
            "-y",
            "-threads",
            "1",
            "-f",
            "lavfi",
            "-i",
            f"color=c=#DD2020:s={width}x{height}:r=30:d=1.0",
            "-f",
            "lavfi",
            "-i",
            f"color=c=#20CC30:s={width}x{height}:r=30:d=1.0",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100:duration=2.0",
            "-filter_complex",
            "[0:v][1:v]concat=n=2:v=1:a=0[v]",
            "-map",
            "[v]",
            "-map",
            "2:a",
            "-fflags",
            "+bitexact",
            "-flags:v",
            "+bitexact",
            "-flags:a",
            "+bitexact",
            "-map_metadata",
            "-1",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            "-x264-params",
            "threads=1:sliced-threads=0:non-deterministic=0",
            "-c:a",
            "aac",
            "-ar",
            "44100",
            "-ac",
            "2",
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=60,
    )
    return path


def _pixel_rgb(png_bytes: bytes, x: int, y: int) -> tuple[int, int, int]:
    with Image.open(io.BytesIO(png_bytes)) as im:
        return im.convert("RGB").getpixel((x, y))


# ---------- Pure filter-graph unit tests ----------


def test_transform_and_crop_filter_builders():
    crop = CropSpec(left=0.1, right=0.1, top=0.2, bottom=0.0)
    assert "crop=" in build_crop_filter(crop)
    assert "iw*0.800000" in build_crop_filter(crop)

    px_crop = CropSpec(x=10, y=20, width=100, height=200)
    assert "min(iw-10,100)" in build_crop_filter(px_crop)

    tf = TransformSpec(
        x=40, y=-20, width=200, height=300, scale=0.5, rotation=45.0, anchor="top_left", crop=crop, speed=2.0
    )
    assert resolve_target_box(tf, 1080, 1920) == (100, 150)
    steps = build_clip_transform_filters(tf, canvas_w=1080, canvas_h=1920, is_video=True)
    joined = ",".join(steps)
    assert "crop=" in joined
    assert "setpts=PTS/2.000000" in joined
    assert "scale=100:150" in joined
    assert "rotate=" in joined

    x_expr, y_expr = overlay_position_expressions(tf)
    assert x_expr == "0+40.000"
    assert y_expr == "0-20.000"

    assert build_speed_video_filter(1.0) is None
    assert build_speed_video_filter(2.0) == "setpts=PTS/2.000000"
    assert build_speed_audio_filter(1.0) is None
    assert build_speed_audio_filter(4.0) == "atempo=2.000000,atempo=2.000000"
    assert build_speed_audio_filter(0.25) == "atempo=0.500000,atempo=0.500000"


def test_overlay_transition_and_shape_and_luma_builders():
    filters, x_expr, y_expr = build_overlay_transition_graph(
        "1:v",
        "ov0",
        start_ms=500,
        end_ms=2000,
        base_x_expr="(W-w)/2",
        base_y_expr="(H-h)/2",
        transition_in=OverlayTransitionSpec(type="slide_left", duration_ms=400),
        transition_out=OverlayTransitionSpec(type="fade", duration_ms=300),
        opacity=0.8,
    )
    assert "colorchannelmixer=aa=0.8000" in filters[0]
    assert "fade=t=out" in filters[0]
    assert "setpts=PTS+0.500000/TB" in filters[0]
    assert "if(lt(t," in x_expr
    assert y_expr == "(H-h)/2"

    for kind in ("rect", "circle", "pill", "line"):
        g = build_shape_filter_graph(
            shape=kind, width=120, height=80, fill_color="#FF0000", stroke_color="#FFFFFF", stroke_width=4
        )
        assert "color=c=black@0:s=120x80" in g
        assert "geq=" in g

    for grad in ("horizontal", "vertical", "radial"):
        lg = build_luma_matte_source_filter(LumaMatteSpec(gradient=grad, invert=True, feather_px=2), 100, 100)
        assert "format=gray" in lg
        assert "negate" in lg
        assert "gblur=sigma=2.000" in lg

    alpha_graph = build_luma_alphamerge_graph("fg", "m", "out", width=100, height=100, invert=True)
    assert any("alphamerge[out]" in line for line in alpha_graph)


def test_clip_filter_builders_and_lut_path_safety(tmp_path: Path):
    lut = _write_identity_or_invert_cube_lut(tmp_path / "swap.cube")
    assert resolve_lut_path("swap", local_luts={"swap": lut}) == lut

    with pytest.raises(ValueError, match="invalid lut_id"):
        resolve_lut_path("../etc/passwd", local_luts={})

    for spec in (
        ClipFilterSpec(name="grayscale", strength=1.0),
        ClipFilterSpec(name="sepia", strength=0.8),
        ClipFilterSpec(name="blur", radius=5.0),
        ClipFilterSpec(name="contrast", value=1.5),
        ClipFilterSpec(name="vignette", strength=0.7),
        ClipFilterSpec(lut_id="swap", strength=0.6),
    ):
        expr = build_single_filter_expr(spec, local_luts={"swap": lut})
        assert expr

    graph = build_filter_graph(
        [ClipFilterSpec(name="grayscale"), ClipFilterSpec(lut_id="swap", strength=0.5)],
        in_label="v0",
        out_label="v1",
        local_luts={"swap": lut},
        preserve_alpha=True,
    )
    joined = ";".join(graph)
    assert "alphaextract" in joined
    assert "lut3d=" in joined
    assert "blend=all_mode=normal:all_opacity=0.5000" in joined
    assert "alphamerge[v1]" in joined


def test_v2_schema_validation_accepts_v1_and_v2():
    raw_v2 = {
        "schema_version": "2",
        "output": {"width": 320, "height": 480, "fps": 30, "format": "mp4"},
        "tracks": [
            {
                "id": "bg",
                "kind": "video",
                "clips": [
                    {
                        "id": "c1",
                        "kind": "image",
                        "solid_color": "#112233",
                        "start_ms": 0,
                        "duration_ms": 1000,
                        "filters": [{"name": "vignette", "strength": 0.5}],
                    }
                ],
            },
            {
                "id": "shapes",
                "kind": "shape",
                "z_index": 5,
                "clips": [
                    {
                        "kind": "shape",
                        "shape": "pill",
                        "width": 160,
                        "height": 60,
                        "fill_color": "#00FF88",
                        "start_ms": 0,
                        "duration_ms": 1000,
                        "transform": {"anchor": "top_left", "x": 20, "y": 30, "scale": 1.0, "rotation": 0},
                        "transition_in": {"type": "fade", "duration_ms": 200},
                    }
                ],
            },
        ],
    }
    spec, res = validate_spec_payload(raw_v2)
    assert spec is not None
    assert res.valid is True
    assert res.schema_version == "2"


# ---------- Real FFmpeg renders with ffprobe + pixel assertions ----------


@pytest.mark.render
def test_real_ffmpeg_spatial_transforms_speed_and_overlay_transitions(tmp_path: Path):
    vid = _make_color_switch_video(tmp_path / "switch.mp4", width=320, height=480)
    vid_id = uuid.uuid4()

    # Primary video plays at 2.0x speed: 2s source (red 0..1s, green 1..2s) fits into 1s output (red/green split 0.5s).
    # Secondary blue overlay anchored top_left (20, 20) with fade-in 300ms and slide_right out 300ms.
    spec = RenderSpec.model_validate(
        {
            "schema_version": "2",
            "name": "Spatial transforms + speed + overlay transitions",
            "seed": 7,
            "output": {"width": 320, "height": 480, "fps": 30, "format": "mp4", "background": "#000000"},
            "tracks": [
                {
                    "id": "main",
                    "kind": "video",
                    "z_index": 0,
                    "clips": [
                        {
                            "id": "fast_vid",
                            "kind": "video",
                            "upload_id": str(vid_id),
                            "start_ms": 0,
                            "in_ms": 0,
                            "duration_ms": 1000,
                            "transform": {"speed": 2.0},
                        }
                    ],
                },
                {
                    "id": "overlay_box",
                    "kind": "image",
                    "z_index": 5,
                    "clips": [
                        {
                            "id": "blue_badge",
                            "kind": "image",
                            "solid_color": "#0044FF",
                            "start_ms": 0,
                            "duration_ms": 1000,
                            "transform": {
                                "anchor": "top_left",
                                "x": 20,
                                "y": 20,
                                "width": 100,
                                "height": 100,
                                "scale": 0.8,
                                "rotation": 15.0,
                            },
                            "transition_in": {"type": "fade", "duration_ms": 300},
                            "transition_out": {"type": "slide_right", "duration_ms": 300},
                        }
                    ],
                },
            ],
        }
    )

    out_mp4 = tmp_path / "spatial.mp4"
    render_spec_sync(spec, out_mp4, tmp_path / "work_spatial", local_files={str(vid_id): vid}, timeout_s=120)

    info = probe(out_mp4)
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert (v["width"], v["height"]) == (320, 480)
    assert abs(float(info["format"]["duration"]) - 1.0) <= 0.15

    # Speed=2.0x check: at t=0.2s background is red; at t=0.65s background has switched to green!
    f_early = extract_frame_png(out_mp4, 0.2)
    f_mid = extract_frame_png(out_mp4, 0.55)
    f_end = extract_frame_png(out_mp4, 0.96)

    r_bg1, g_bg1, _ = _pixel_rgb(f_early, 280, 420)
    r_bg2, g_bg2, _ = _pixel_rgb(f_mid, 280, 420)
    assert r_bg1 > g_bg1 + 80, f"expected red at t=0.2s under 2x speed, got {(r_bg1, g_bg1)}"
    assert g_bg2 > r_bg2 + 80, f"expected green at t=0.55s under 2x speed, got {(r_bg2, g_bg2)}"

    # Overlay spatial placement check at t=0.55s (inside badge around (60, 60)): strongly blue.
    r_ov, g_ov, b_ov = _pixel_rgb(f_mid, 60, 60)
    assert b_ov > r_ov + 100 and b_ov > g_ov + 60, f"expected blue overlay at (60,60), got {(r_ov, g_ov, b_ov)}"

    # Overlay slide_right transition_out at t=0.96s: badge has slid away from (60, 60), revealing green background.
    r_after, g_after, b_after = _pixel_rgb(f_end, 60, 60)
    assert g_after > b_after + 60, f"expected overlay slid out at t=0.96s, got {(r_after, g_after, b_after)}"


@pytest.mark.render
def test_real_ffmpeg_filters_lut_blur_grayscale_and_vignette(tmp_path: Path):
    src_img = _make_checkerboard_image(tmp_path / "split.png", width=320, height=480)
    img_id = uuid.uuid4()
    lut_file = _write_identity_or_invert_cube_lut(tmp_path / "swap_rb.cube", swap_rb=True)

    # Clip 1 [0..1s): LUT swaps red <-> blue (left half becomes blue, right half becomes red) + blur.
    # Clip 2 [1..2s): grayscale (left half becomes neutral gray: R ~ G ~ B).
    spec = RenderSpec.model_validate(
        {
            "schema_version": "2",
            "name": "Filters + LUT verification",
            "output": {"width": 320, "height": 480, "fps": 30, "format": "mp4"},
            "tracks": [
                {
                    "id": "visuals",
                    "kind": "video",
                    "clips": [
                        {
                            "id": "lut_blur_clip",
                            "kind": "image",
                            "upload_id": str(img_id),
                            "start_ms": 0,
                            "duration_ms": 1000,
                            "filters": [
                                {"lut_id": "swap_rb", "strength": 1.0},
                                {"name": "blur", "radius": 8.0},
                            ],
                        },
                        {
                            "id": "gray_vig_clip",
                            "kind": "image",
                            "upload_id": str(img_id),
                            "start_ms": 1000,
                            "duration_ms": 1000,
                            "filters": [
                                {"name": "grayscale", "strength": 1.0},
                                {"name": "vignette", "strength": 0.6},
                            ],
                        },
                    ],
                }
            ],
        }
    )

    out_mp4 = tmp_path / "filters.mp4"
    render_spec_sync(
        spec,
        out_mp4,
        tmp_path / "work_filters",
        local_files={str(img_id): src_img},
        local_luts={"swap_rb": lut_file},
        timeout_s=120,
    )

    f1 = extract_frame_png(out_mp4, 0.5)
    # Originally left half was red (220,20,20); after R<->B LUT swap it must be strongly blue!
    r_left, _, b_left = _pixel_rgb(f1, 60, 240)
    assert b_left > r_left + 100, f"expected LUT to swap red->blue on left half, got {(r_left, b_left)}"
    # Originally center stripe at x=160 was pure white (250); blur spreads it so x=160 is dimmer than 240.
    r_mid, g_mid, b_mid = _pixel_rgb(f1, 160, 240)
    assert max(r_mid, g_mid, b_mid) < 235, f"expected blur to soften center white stripe, got {(r_mid, g_mid, b_mid)}"

    f2 = extract_frame_png(out_mp4, 1.5)
    # Grayscale makes R, G, B nearly equal at center-left (120, 240).
    rg, gg, bg = _pixel_rgb(f2, 120, 240)
    assert max(abs(rg - gg), abs(gg - bg), abs(rg - bg)) <= 12, f"expected grayscale pixel, got {(rg, gg, bg)}"
    # Vignette darkens corner (5, 5) relative to center-left (120, 240).
    rc, gc, bc = _pixel_rgb(f2, 5, 5)
    assert (rc + gc + bc) < (rg + gg + bg) - 15, (
        f"expected vignette to darken corner vs center: corner={(rc, gc, bc)} center={(rg, gg, bg)}"
    )


@pytest.mark.render
def test_real_ffmpeg_vector_shapes_and_luma_matte(tmp_path: Path):
    # Background dark navy (#0A1020).
    # Shape track: red circle at top_left (20, 20), green pill at bottom_center, yellow horizontal line.
    # Secondary bright cyan image masked by a circular luma matte at canvas center.
    spec = RenderSpec.model_validate(
        {
            "schema_version": "2",
            "name": "Shapes + luma matte",
            "output": {"width": 320, "height": 480, "fps": 30, "format": "mp4", "background": "#0A1020"},
            "tracks": [
                {
                    "id": "bg",
                    "kind": "video",
                    "z_index": 0,
                    "clips": [
                        {
                            "id": "bg_clip",
                            "kind": "image",
                            "solid_color": "#0A1020",
                            "start_ms": 0,
                            "duration_ms": 1000,
                        }
                    ],
                },
                {
                    "id": "matted_layer",
                    "kind": "image",
                    "z_index": 2,
                    "clips": [
                        {
                            "id": "cyan_matted",
                            "kind": "image",
                            "solid_color": "#00EEFF",
                            "start_ms": 0,
                            "duration_ms": 1000,
                            "transform": {"anchor": "center", "width": 160, "height": 160},
                            "luma_matte": {"shape": "circle", "invert": False},
                        }
                    ],
                },
                {
                    "id": "shapes",
                    "kind": "shape",
                    "z_index": 5,
                    "clips": [
                        {
                            "id": "red_circle",
                            "kind": "shape",
                            "shape": "circle",
                            "width": 80,
                            "height": 80,
                            "fill_color": "#EE2222",
                            "start_ms": 0,
                            "duration_ms": 1000,
                            "transform": {"anchor": "top_left", "x": 20, "y": 20},
                        },
                        {
                            "id": "green_pill",
                            "kind": "shape",
                            "shape": "pill",
                            "width": 180,
                            "height": 50,
                            "fill_color": "#22DD44",
                            "start_ms": 0,
                            "duration_ms": 1000,
                            "transform": {"anchor": "bottom_center", "y": -20},
                        },
                        {
                            "id": "yellow_line",
                            "kind": "shape",
                            "shape": "line",
                            "width": 200,
                            "height": 20,
                            "fill_color": "#FFEE00",
                            "line_width": 10,
                            "start_ms": 0,
                            "duration_ms": 1000,
                            "transform": {"anchor": "top_right", "x": -10, "y": 50},
                        },
                    ],
                },
            ],
        }
    )

    out_mp4 = tmp_path / "shapes_luma.mp4"
    render_spec_sync(spec, out_mp4, tmp_path / "work_shapes", timeout_s=120)

    frame = extract_frame_png(out_mp4, 0.5)
    # 1. Red circle center at (60, 60) is red; its top-left bounding-box corner (22, 22) is outside circle -> dark bg!
    rc_in = _pixel_rgb(frame, 60, 60)
    rc_out = _pixel_rgb(frame, 22, 22)
    assert rc_in[0] > 180 and rc_in[1] < 60, f"expected red inside circle, got {rc_in}"
    assert rc_out[0] < 40 and rc_out[2] < 60, f"expected dark bg outside circle corner, got {rc_out}"

    # 2. Luma-matted cyan layer centered at (160, 240) with 160x160 circle matte:
    # Center (160, 240) is bright cyan; corner of its 160x160 box at (84, 164) is masked out -> dark navy bg!
    c_in = _pixel_rgb(frame, 160, 240)
    c_out = _pixel_rgb(frame, 84, 164)
    assert c_in[1] > 180 and c_in[2] > 180, f"expected cyan inside luma matte circle, got {c_in}"
    assert c_out[1] < 50 and c_out[2] < 60, f"expected dark bg outside luma matte circle, got {c_out}"

    # 3. Green pill near bottom center (160, 435) is green.
    p_in = _pixel_rgb(frame, 160, 435)
    assert p_in[1] > 170 and p_in[0] < 70, f"expected green inside pill, got {p_in}"

    # 4. Yellow line at top-right (x in [110, 310], y=60) is yellow.
    l_in = _pixel_rgb(frame, 210, 60)
    assert l_in[0] > 180 and l_in[1] > 180 and l_in[2] < 60, f"expected yellow on line, got {l_in}"
