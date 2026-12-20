"""Tests for pure-CPU Pillow/NumPy image tools in video_studio.tools.image_basic."""

from __future__ import annotations

from pathlib import Path

import jsonschema
import numpy as np
import pytest
from PIL import Image, ImageDraw

from video_studio.tools import TOOLS, get_tool
from video_studio.tools.base import ToolInputError
from video_studio.tools.image_basic import (
    BUNDLED_FONT_PATH,
    SOCIAL_PRESETS,
    CheckerboardTool,
    ColorExtractTool,
    CoordinateFindTool,
    ImageBoardTool,
    SocialResizeTool,
    SpeechBubbleTool,
)

IMAGE_TOOL_NAMES = (
    "social-resize",
    "checkerboard",
    "color-extract",
    "coordinate-find",
    "speech-bubble",
    "image-board",
)


def _save_png(img: Image.Image, path: Path) -> Path:
    img.save(path, format="PNG")
    return path


def test_registry_lists_and_loads_all_image_tools():
    for name in IMAGE_TOOL_NAMES:
        assert name in TOOLS
        tool = get_tool(name)
        assert tool.name == name
        assert tool.category == "image"
        assert tool.summary
        assert tool.available() == (True, "")
        jsonschema.Draft202012Validator.check_schema(tool.params_schema)

    with pytest.raises(KeyError):
        get_tool("does-not-exist")


def test_bundled_font_exists():
    assert BUNDLED_FONT_PATH.is_file()


# ---------------------------------------------------------------------------
# social-resize
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("preset", "expected_size"),
    [
        ("ig-post", (1080, 1080)),
        ("ig-portrait", (1080, 1350)),
        ("tiktok", (1080, 1920)),
        ("yt-thumbnail", (1280, 720)),
        ("x-post", (1600, 900)),
        ("linkedin-post", (1200, 627)),
        ("pinterest-pin", (1000, 1500)),
    ],
)
def test_social_resize_presets_cover_all_platforms(tmp_path: Path, preset: str, expected_size: tuple[int, int]):
    src = _save_png(Image.new("RGB", (80, 60), (40, 120, 200)), tmp_path / "src.png")
    tool = SocialResizeTool()
    out = tool.run({"image": src}, {"preset": preset, "mode": "fill"}, tmp_path / "out")

    assert len(out.files) == 1
    assert out.files[0].is_file()
    with Image.open(out.files[0]) as res:
        assert res.size == expected_size
    assert out.data["output_size"] == list(expected_size)
    assert out.data["preset"] == preset
    assert SOCIAL_PRESETS[preset] == expected_size


def test_social_resize_fit_letterbox_and_custom_dimensions(tmp_path: Path):
    src = _save_png(Image.new("RGB", (100, 50), (20, 200, 40)), tmp_path / "wide.png")
    tool = SocialResizeTool()
    out = tool.run(
        {"image": src},
        {"width": 100, "height": 100, "mode": "fit", "background": "#ff00ff", "format": "png"},
        tmp_path / "out",
    )
    with Image.open(out.files[0]) as res:
        assert res.size == (100, 100)
        # Top letterbox bar should be magenta; center should be green.
        assert res.getpixel((50, 5))[:3] == (255, 0, 255)
        assert res.getpixel((50, 50))[:3] == (20, 200, 40)
    assert out.data["paste_box"] == [0, 25, 100, 75]


def test_social_resize_smart_crop_saliency_tracks_offcenter_subject(tmp_path: Path):
    # Flat dark gray 200x100 canvas with a bright high-contrast striped subject near the far right.
    img = Image.new("RGB", (200, 100), (30, 30, 30))
    draw = ImageDraw.Draw(img)
    draw.rectangle([150, 20, 190, 80], fill=(255, 220, 0))
    for y in range(24, 78, 6):
        draw.line([(152, y), (188, y)], fill=(220, 20, 20), width=2)
    src = _save_png(img, tmp_path / "subject_right.png")

    tool = SocialResizeTool()
    sal = tool.run(
        {"image": src},
        {"width": 64, "height": 64, "mode": "smart-crop", "crop_anchor": "saliency"},
        tmp_path / "sal",
    )
    ctr = tool.run(
        {"image": src},
        {"width": 64, "height": 64, "mode": "smart-crop", "crop_anchor": "center"},
        tmp_path / "ctr",
    )
    # Center crop on 200x100 -> x0 = 50; saliency crop must shift right to include x in 150..190.
    assert ctr.data["crop_box"][0] == 50
    assert sal.data["crop_box"][0] > ctr.data["crop_box"][0] + 20
    assert sal.data["crop_box"][2] >= 185


def test_social_resize_validation_errors(tmp_path: Path):
    src = _save_png(Image.new("RGB", (40, 40), (0, 0, 0)), tmp_path / "tiny.png")
    tool = SocialResizeTool()

    with pytest.raises(ToolInputError):
        tool.validate({}, {"preset": "ig-post"})
    with pytest.raises(ToolInputError):
        tool.validate({"image": src}, {})
    with pytest.raises(ToolInputError):
        tool.validate({"image": src}, {"preset": "unknown-platform"})
    with pytest.raises(ToolInputError):
        tool.validate({"image": src}, {"preset": "ig-post", "mode": "stretch"})
    with pytest.raises(ToolInputError):
        tool.validate({"image": src}, {"preset": "ig-post", "extra_field": 1})


# ---------------------------------------------------------------------------
# checkerboard
# ---------------------------------------------------------------------------


def test_checkerboard_generates_exact_pattern_and_alpha(tmp_path: Path):
    tool = CheckerboardTool()
    out = tool.run(
        {},
        {"size": [64, 48], "square": 16, "colors": ["#ff0000", "transparent"]},
        tmp_path / "out",
    )
    assert len(out.files) == 1
    with Image.open(out.files[0]) as res:
        assert res.size == (64, 48)
        assert res.mode == "RGBA"
        assert res.getpixel((0, 0)) == (255, 0, 0, 255)
        assert res.getpixel((16, 0)) == (0, 0, 0, 0)
        assert res.getpixel((0, 16)) == (0, 0, 0, 0)
        assert res.getpixel((16, 16)) == (255, 0, 0, 255)
    assert out.data["width"] == 64
    assert out.data["height"] == 48
    assert out.data["square"] == 16
    assert out.data["colors"] == ["#ff0000", "#00000000"]


def test_checkerboard_square_int_size_and_validation(tmp_path: Path):
    tool = CheckerboardTool()
    out = tool.run({}, {"size": 32, "square": 8, "colors": ["black", "white"], "format": "jpeg"}, tmp_path / "out")
    with Image.open(out.files[0]) as res:
        assert res.size == (32, 32)
        assert res.format == "JPEG"

    with pytest.raises(ToolInputError):
        tool.validate({}, {"square": 0})
    with pytest.raises(ToolInputError):
        tool.validate({}, {"colors": ["#ffffff"]})
    with pytest.raises(ToolInputError):
        tool.validate({}, {"colors": ["not-a-color", "#000000"]})


# ---------------------------------------------------------------------------
# color-extract
# ---------------------------------------------------------------------------


def test_color_extract_kmeans_percentages_and_swatch(tmp_path: Path):
    # 100x100 image: 50 rows red, 30 rows blue, 20 rows green.
    arr = np.zeros((100, 100, 3), dtype=np.uint8)
    arr[0:50, :] = (220, 20, 20)
    arr[50:80, :] = (20, 40, 220)
    arr[80:100, :] = (20, 200, 60)
    src = _save_png(Image.fromarray(arr, mode="RGB"), tmp_path / "blocks.png")

    tool = ColorExtractTool()
    out1 = tool.run({"image": src}, {"k": 3, "swatch_width": 360, "swatch_height": 100, "seed": 7}, tmp_path / "o1")
    out2 = tool.run({"image": src}, {"k": 3, "swatch_width": 360, "swatch_height": 100, "seed": 7}, tmp_path / "o2")

    assert out1.data == out2.data  # Deterministic seed
    palette = out1.data["palette"]
    assert len(palette) == 3
    assert [c["hex"] for c in palette] == ["#dc1414", "#1428dc", "#14c83c"]
    assert [c["percentage"] for c in palette] == [50.0, 30.0, 20.0]

    assert len(out1.files) == 1
    with Image.open(out1.files[0]) as swatch:
        assert swatch.size == (360, 100)


def test_color_extract_ignores_transparent_and_handles_single_color(tmp_path: Path):
    img = Image.new("RGBA", (40, 40), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rectangle([10, 10, 29, 29], fill=(10, 150, 240, 255))
    src = _save_png(img, tmp_path / "alpha.png")

    tool = ColorExtractTool()
    out = tool.run({"image": src}, {"k": 5, "ignore_transparent": True}, tmp_path / "out")
    assert out.data["k"] == 1
    assert out.data["total_pixels"] == 400
    assert out.data["palette"][0]["hex"] == "#0a96f0"
    assert out.data["palette"][0]["percentage"] == 100.0

    with pytest.raises(ToolInputError):
        tool.validate({"image": src}, {"k": 0})


# ---------------------------------------------------------------------------
# coordinate-find
# ---------------------------------------------------------------------------


def test_coordinate_find_color_mode_clusters_and_percent_coords(tmp_path: Path):
    img = Image.new("RGB", (100, 80), (10, 10, 10))
    draw = ImageDraw.Draw(img)
    # Large red box at x=20..39, y=10..29 (20x20 = 400 px, center 29.5, 19.5)
    draw.rectangle([20, 10, 39, 29], fill=(250, 10, 10))
    # Smaller red box at x=70..79, y=50..59 (10x10 = 100 px)
    draw.rectangle([70, 50, 79, 59], fill=(250, 10, 10))
    src = _save_png(img, tmp_path / "dots.png")

    tool = CoordinateFindTool()
    out = tool.run(
        {"image": src},
        {"mode": "color", "color": "#fa0a0a", "tolerance": 5.0, "cluster": True},
        tmp_path / "out",
    )
    assert out.files == []
    assert out.data["match_count"] == 2
    best = out.data["best"]
    assert best is not None
    assert best["area"] == 400
    assert best["bbox"] == {"x": 20, "y": 10, "width": 20, "height": 20}
    assert pytest.approx(best["x"], abs=0.5) == 29.5
    assert pytest.approx(best["y"], abs=0.5) == 19.5
    assert pytest.approx(best["x_pct"], abs=0.5) == 29.5
    assert pytest.approx(best["y_pct"], abs=0.5) == 24.375

    # No match case.
    miss = tool.run({"image": src}, {"mode": "color", "color": "#00ff00", "tolerance": 5.0}, tmp_path / "miss")
    assert miss.data["match_count"] == 0
    assert miss.data["best"] is None


def test_coordinate_find_template_mode_exact_and_annotated(tmp_path: Path):
    rng = np.random.default_rng(123)
    bg = rng.integers(0, 80, size=(80, 100, 3), dtype=np.uint8)
    patch = rng.integers(140, 255, size=(16, 20, 3), dtype=np.uint8)
    bg[25:41, 60:80] = patch
    src = _save_png(Image.fromarray(bg, mode="RGB"), tmp_path / "scene.png")
    tpl = _save_png(Image.fromarray(patch, mode="RGB"), tmp_path / "patch.png")

    tool = CoordinateFindTool()
    out = tool.run(
        {"image": src, "template": tpl},
        {"mode": "template", "threshold": 0.95, "annotate": True},
        tmp_path / "out",
    )
    assert out.data["mode"] == "template"
    assert out.data["match_count"] >= 1
    best = out.data["best"]
    assert best["bbox"] == {"x": 60, "y": 25, "width": 20, "height": 16}
    assert best["score"] >= 0.999
    assert len(out.files) == 1
    assert out.files[0].is_file()

    # Low-contrast textured patch on a similar-brightness background still localizes uniquely.
    lc_bg = rng.integers(120, 136, size=(60, 80, 3), dtype=np.uint8)
    lc_patch = rng.integers(112, 144, size=(12, 12, 3), dtype=np.uint8)
    lc_bg[30:42, 15:27] = lc_patch
    lc_src = _save_png(Image.fromarray(lc_bg, mode="RGB"), tmp_path / "lc_scene.png")
    lc_tpl = _save_png(Image.fromarray(lc_patch, mode="RGB"), tmp_path / "lc_patch.png")
    lc_out = tool.run({"image": lc_src, "template": lc_tpl}, {"mode": "template", "threshold": 0.9}, tmp_path / "lc")
    assert lc_out.data["match_count"] == 1
    assert lc_out.data["best"]["bbox"] == {"x": 15, "y": 30, "width": 12, "height": 12}

    # Template larger than image must raise ToolInputError.
    big_tpl = _save_png(Image.new("RGB", (120, 90), (255, 255, 255)), tmp_path / "big.png")
    with pytest.raises(ToolInputError):
        tool.run({"image": src, "template": big_tpl}, {"mode": "template"}, tmp_path / "err")


# ---------------------------------------------------------------------------
# speech-bubble
# ---------------------------------------------------------------------------


def test_speech_bubble_draws_wrapped_text_and_tail_on_image(tmp_path: Path):
    base = Image.new("RGB", (400, 300), (20, 60, 120))
    src = _save_png(base, tmp_path / "bg.png")

    tool = SpeechBubbleTool()
    out = tool.run(
        {"image": src},
        {
            "text": "This is a speech bubble with enough words to automatically wrap onto multiple lines!",
            "x": 200,
            "y": 250,
            "max_width": 220,
            "font_size": 20,
            "fill_color": "#ffffff",
            "stroke_color": "#000000",
            "text_color": "#000000",
        },
        tmp_path / "out",
    )
    assert len(out.files) == 1
    assert len(out.data["lines"]) >= 3
    assert out.data["font"] == "DejaVuSans-Bold.ttf"
    bx0, by0, bx1, by1 = out.data["bubble_box"]
    assert bx1 - bx0 <= 240
    assert by1 < 250  # Auto-placed above target (200, 250).

    with Image.open(out.files[0]) as rendered:
        assert rendered.size == (400, 300)
        # Bubble interior should differ from original blue background.
        diff = np.abs(np.asarray(rendered.convert("RGB"), dtype=np.int16) - np.asarray(base, dtype=np.int16))
        assert diff[by0:by1, bx0:bx1].sum() > 10000
        # Tail region between bottom of bubble and target (200, 250) should also have painted pixels.
        assert diff[by1:252, 180:220].sum() > 500


def test_speech_bubble_thought_style_and_standalone_percent_coords(tmp_path: Path):
    tool = SpeechBubbleTool()
    out = tool.run(
        {},
        {
            "text": "Thinking...",
            "x": 50,
            "y": 80,
            "coords": "pct",
            "style": "thought",
            "canvas_width": 300,
            "canvas_height": 200,
        },
        tmp_path / "out",
    )
    assert out.data["target"] == [150.0, 160.0]
    assert out.data["style"] == "thought"
    with Image.open(out.files[0]) as rendered:
        assert rendered.size == (300, 200)
        assert rendered.mode == "RGBA"
        alpha = np.asarray(rendered.getchannel("A"))
        assert alpha.max() == 255
        assert alpha.min() == 0  # Transparent outside bubble

    with pytest.raises(ToolInputError):
        tool.validate({}, {"text": "Hi", "x": 10, "y": 10})
    with pytest.raises(ToolInputError):
        tool.validate({}, {"text": "   ", "x": 10, "y": 10, "canvas_width": 200, "canvas_height": 200})


# ---------------------------------------------------------------------------
# image-board
# ---------------------------------------------------------------------------


def test_image_board_grid_gutters_captions_and_title(tmp_path: Path):
    colors = [(220, 40, 40), (40, 180, 60), (40, 80, 220), (230, 190, 30), (180, 50, 200)]
    paths = {}
    for i, rgb in enumerate(colors):
        paths[f"image_{i}"] = _save_png(Image.new("RGB", (60, 40), rgb), tmp_path / f"img_{i}.png")

    tool = ImageBoardTool()
    out = tool.run(
        paths,
        {
            "columns": 3,
            "tile_width": 80,
            "tile_height": 60,
            "gutter": 10,
            "padding": 12,
            "captions": ["Red", "Green", "Blue", "Yellow", "Purple"],
            "title": "Moodboard",
            "font_size": 14,
            "radius": 8,
            "fit": "cover",
        },
        tmp_path / "out",
    )
    assert len(out.files) == 1
    assert out.data["count"] == 5
    assert out.data["columns"] == 3
    assert out.data["rows"] == 2
    expected_w = 12 * 2 + 3 * 80 + 2 * 10
    assert out.data["output_size"][0] == expected_w
    assert out.data["output_size"][1] > 12 * 2 + 2 * 60 + 10  # Extra height for title + captions
    with Image.open(out.files[0]) as board:
        assert board.size == tuple(out.data["output_size"])


def test_image_board_directory_input_and_contain_mode(tmp_path: Path):
    img_dir = tmp_path / "gallery"
    img_dir.mkdir()
    _save_png(Image.new("RGB", (100, 40), (255, 0, 0)), img_dir / "01.png")
    _save_png(Image.new("RGB", (40, 100), (0, 255, 0)), img_dir / "02.png")

    tool = ImageBoardTool()
    out = tool.run(
        {"images": img_dir},
        {
            "tile_width": 64,
            "tile_height": 64,
            "gutter": 8,
            "padding": 10,
            "fit": "contain",
            "tile_background": "#111111",
        },
        tmp_path / "out",
    )
    assert out.data["count"] == 2
    assert out.data["columns"] == 2
    assert out.data["rows"] == 1
    assert out.data["output_size"] == [10 * 2 + 64 * 2 + 8, 10 * 2 + 64]

    with pytest.raises(ToolInputError):
        tool.validate({}, {})
    with pytest.raises(ToolInputError):
        tool.validate({"images": img_dir}, {"captions": [123]})
