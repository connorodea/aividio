"""Version-bound brand variants, safe admission and actual selected-frame pixels."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
from pathlib import Path

import pytest
from PIL import Image, ImageChops
from pydantic import ValidationError

from video_studio.graphics import creative_spec
from video_studio.graphics.creative_design import (
    CreativeDesign,
    DesignValues,
    bind_design,
    compile_design,
    parse_design,
    parse_values,
)
from video_studio.graphics.render import render_scene
from video_studio.graphics.scene import SceneSpec


def image(color):
    out = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(out, format="PNG")
    return out.getvalue()


GREEN, MAGENTA = image("#00FF00"), image("#FF00FF")


def ref(name, payload):
    return {"asset_id": name, "asset_sha256": hashlib.sha256(payload).hexdigest()}


def payload():
    return {
        "design_id": "explanation",
        "revision": 1,
        "composition": {
            "width": 64,
            "height": 64,
            "fps": 12,
            "frame_count": 12,
            "background": "#101820",
            "layers": [
                {
                    "id": "box",
                    "kind": "rectangle",
                    "width": 12,
                    "height": 12,
                    "end_frame": 12,
                    "color": "#FF0000",
                    "keyframes": [{"frame": 0}, {"frame": 11, "x": 32}],
                },
                {
                    "id": "logo",
                    "kind": "image",
                    "width": 16,
                    "height": 16,
                    "end_frame": 12,
                    **ref("green", GREEN),
                    "keyframes": [{"frame": 0, "y": 32}],
                },
                {
                    "id": "title",
                    "kind": "text",
                    "width": 64,
                    "height": 12,
                    "font_size": 8,
                    "end_frame": 12,
                    "variable": "headline",
                    "keyframes": [{"frame": 0, "y": 52}],
                },
            ],
        },
        "variables": [
            {"kind": "text", "name": "headline", "default": "Hello", "max_length": 30},
            {"kind": "color", "name": "accent", "layer_ids": ["box"], "default": "#FF0000"},
            {
                "kind": "image",
                "name": "brand_image",
                "layer_ids": ["logo"],
                "default": ref("green", GREEN),
                "options": [ref("green", GREEN), ref("magenta", MAGENTA)],
            },
            {
                "kind": "font",
                "name": "brand_font",
                "layer_ids": ["title"],
                "default": "sans-serif",
                "options": ["sans-serif", "dejavu-sans-bold-v1"],
            },
            {
                "kind": "geometry",
                "name": "box_layout",
                "layer_id": "box",
                "default": {
                    "width": {"value": 0.25, "unit": "fraction"},
                    "height": {"value": 0.25, "unit": "fraction"},
                    "x": {"value": 0.125, "unit": "fraction"},
                    "y": {"value": 0.125, "unit": "fraction"},
                },
            },
        ],
    }


def variant():
    return DesignValues.model_validate(
        {
            "canvas": {"width": 128, "height": 64},
            "overrides": [
                {"kind": "text", "name": "headline", "value": "Variant"},
                {"kind": "color", "name": "accent", "value": "#0000FF"},
                {"kind": "image", "name": "brand_image", "value": ref("magenta", MAGENTA)},
                {"kind": "font", "name": "brand_font", "value": "dejavu-sans-bold-v1"},
            ],
        }
    )


def decoded(scene):
    return json.loads(
        re.search(r'<script id="creative-data" type="application/json">(.*?)</script>', scene.html, re.S)[1]
    )


def test_one_immutable_version_binds_multiple_brands_and_responsive_layout():
    design = parse_design(json.dumps(payload()))
    before = design.model_dump_json()
    first, words = bind_design(design, design.reference)
    second, second_words = bind_design(design, design.reference, variant())
    assert words == {"headline": "Hello"} and second_words == {"headline": "Variant"}
    assert (first.layers[0].width, first.layers[0].keyframes[0].x) == (16, 8)
    assert (second.layers[0].width, second.layers[0].keyframes[0].x) == (32, 16)
    assert second.layers[0].keyframes[-1].x == 48
    assert second.layers[0].color == "#0000FF" and second.layers[1].asset_id == "magenta"
    assert design.model_dump_json() == before
    assert parse_design(before).reference == design.reference
    with pytest.raises(ValidationError):
        design.composition.layers[0].width = 20
    scene = compile_design(design, design.reference, variant(), still_frame=6, resolved_images={"magenta": MAGENTA})
    data = decoded(scene)
    assert data["still_frame"] == 6 and data["layers"][2]["text"] == "Variant"
    assert data["layers"][2]["font_id"] == "dejavu-sans-bold-v1"
    assert set(data["fonts"]) == {"dejavu-sans-bold-v1"}


@pytest.mark.parametrize("change", [{"revision": 2}, {"design_id": "other"}, {"sha256": "0" * 64}])
def test_reference_never_follows_latest_or_accepts_modified_content(change):
    design = CreativeDesign.model_validate(payload())
    stale = design.reference.model_copy(update=change)
    with pytest.raises(ValueError, match="reference"):
        bind_design(design, stale)
    other = payload()
    other["composition"]["background"] = "#FFFFFF"
    with pytest.raises(ValueError, match="reference"):
        bind_design(CreativeDesign.model_validate(other), design.reference)


@pytest.mark.parametrize(
    "override",
    [
        {"kind": "text", "name": "headline", "value": "x" * 31},
        {"kind": "color", "name": "headline", "value": "#FFFFFF"},
        {"kind": "text", "name": "missing", "value": "x"},
        {"kind": "image", "name": "brand_image", "value": ref("unknown", GREEN)},
        {"kind": "image", "name": "brand_image", "value": ref("green", MAGENTA)},
        {"kind": "geometry", "name": "box_layout", "value": {"width": {"value": 0.001}, "height": {"value": 2}}},
        {
            "kind": "geometry",
            "name": "box_layout",
            "value": {"width": {"value": 5}, "height": {"value": 5}, "fit": "cover"},
        },
        {"kind": "geometry", "name": "box_layout", "value": {"width": {"value": 8192}, "height": {"value": 2}}},
    ],
)
def test_binding_rejects_invalid_overrides_before_render(override):
    design = CreativeDesign.model_validate(payload())
    with pytest.raises(ValueError):
        bind_design(design, design.reference, DesignValues.model_validate({"overrides": [override]}))


@pytest.mark.parametrize(
    "override",
    [
        {"kind": "color", "name": "accent", "value": "url(https://example.com)"},
        {"kind": "color", "name": "accent", "value": True},
        {"kind": "font", "name": "brand_font", "value": "/untrusted/font.ttf"},
        {"kind": "font", "name": "brand_font", "value": "https://example.com/font.ttf"},
        {"kind": "image", "name": "brand_image", "value": {"asset_id": "../file", "asset_sha256": "0" * 64}},
        {"kind": "geometry", "name": "box_layout", "value": {"width": {"value": float("nan")}, "height": {"value": 2}}},
        {
            "kind": "geometry",
            "name": "box_layout",
            "value": {"width": {"value": 3, "unit": "calc()"}, "height": {"value": 2}},
        },
        {"kind": "geometry", "name": "box_layout", "value": {"width": {"value": True}, "height": {"value": 2}}},
    ],
)
def test_untrusted_types_expressions_and_paths_are_not_values(override):
    with pytest.raises(ValueError):
        DesignValues.model_validate({"overrides": [override]})


@pytest.mark.parametrize(
    "which",
    [
        "duplicate_name",
        "duplicate_target",
        "missing_target",
        "wrong_target",
        "text_slots",
        "bad_default",
        "hash_conflict",
        "options",
        "fit",
    ],
)
def test_invalid_stored_designs_are_refused(which):
    data = payload()
    if which == "duplicate_name":
        data["variables"].append(data["variables"][0])
    elif which == "duplicate_target":
        data["variables"].append({**data["variables"][1], "name": "second"})
    elif which == "missing_target":
        data["variables"][1]["layer_ids"] = ["absent"]
    elif which == "wrong_target":
        data["variables"][3]["layer_ids"] = ["box"]
    elif which == "text_slots":
        data["variables"][0]["name"] = "unused"
    elif which == "bad_default":
        data["variables"][0]["max_length"] = 1
    elif which == "hash_conflict":
        data["variables"][2]["options"][1] = ref("green", MAGENTA)
    elif which == "options":
        data["variables"][3]["options"] = ["dejavu-sans-bold-v1"]
    else:
        data["variables"][-1]["default"]["fit"] = "cover"
    with pytest.raises(ValueError):
        CreativeDesign.model_validate(data)


@pytest.mark.parametrize(
    "raw",
    [
        '{"canvas":{},"canvas":{}}',
        '{"overrides":[{"kind":"text","kind":"color"}]}',
        '{"x":NaN}',
        '{"x":Infinity}',
        "[]",
        '{"html":"<script>"}',
        '{"x":"' + "a" * 65536 + '"}',
    ],
)
def test_json_admission_rejects_duplicates_nonfinite_and_oversize(raw):
    with pytest.raises(ValueError):
        parse_values(raw)


def test_inert_text_and_missing_or_tampered_images_are_refused_at_compile():
    design = CreativeDesign.model_validate(payload())
    value = "</ScRiPt><script>x</script>"
    values = parse_values(json.dumps({"overrides": [{"kind": "text", "name": "headline", "value": value}]}))
    scene = compile_design(design, design.reference, values, resolved_images={"green": GREEN})
    assert value not in scene.html and decoded(scene)["layers"][2]["text"] == value
    for images in ({}, {"green": MAGENTA}, {"green": GREEN, "extra": GREEN}):
        with pytest.raises(ValueError):
            compile_design(design, design.reference, resolved_images=images)


def test_font_hash_and_resource_bounds_fail_closed(tmp_path, monkeypatch):
    directory = tmp_path / "assets" / "fonts"
    directory.mkdir(parents=True)
    monkeypatch.setattr(creative_spec, "files", lambda _: tmp_path)
    design = CreativeDesign.model_validate(payload())
    for content in (None, b"bad", b"x" * 705684, b"x" * 705685):
        if content is not None:
            (directory / "DejaVuSans-Bold.ttf").write_bytes(content)
        with pytest.raises(ValueError, match="font"):
            compile_design(design, design.reference, variant(), resolved_images={"magenta": MAGENTA})


def test_default_background_image_fit_and_override_duplicates():
    data = payload()
    data["variables"].extend(
        [
            {"kind": "color", "name": "paper", "default": "#FFEECC", "background": True},
            {
                "kind": "geometry",
                "name": "logo_layout",
                "layer_id": "logo",
                "default": {
                    "width": {"value": 0.5, "unit": "fraction"},
                    "height": {"value": 0.5, "unit": "fraction"},
                    "fit": "cover",
                },
            },
        ]
    )
    design = CreativeDesign.model_validate(data)
    bound, _ = bind_design(design, design.reference, variant())
    assert bound.background == "#FFEECC"
    assert (bound.layers[1].width, bound.layers[1].height, bound.layers[1].fit) == (64, 32, "cover")
    adjusted = DesignValues.model_validate(
        {
            "overrides": [
                {
                    "kind": "geometry",
                    "name": "logo_layout",
                    "value": {
                        "width": {"value": 20},
                        "height": {"value": 10},
                        "x": {"value": 4},
                        "y": {"value": 2},
                        "fit": "fill",
                    },
                }
            ]
        }
    )
    changed, _ = bind_design(design, design.reference, adjusted)
    logo = changed.layers[1]
    assert (logo.width, logo.height, logo.fit, logo.keyframes[0].x, logo.keyframes[0].y) == (20, 10, "fill", 4, 34)
    with pytest.raises(ValueError, match="duplicate"):
        DesignValues(overrides=(variant().overrides[0], variant().overrides[0]))
    for which in ("variables", "options", "layer_ids"):
        bad = payload()
        if which == "variables":
            bad["variables"].append({**bad["variables"][0]})
        elif which == "options":
            bad["variables"][2]["options"].append(bad["variables"][2]["options"][0])
        else:
            bad["variables"][2]["layer_ids"] = ["logo", "logo"]
        with pytest.raises(ValueError, match="duplicate|unique"):
            CreativeDesign.model_validate(bad)


def test_json_design_keys_limits_revision_and_canvas_admission():
    original = payload()
    serialized = json.dumps(original)
    with pytest.raises(ValueError, match="duplicate JSON key"):
        parse_design(serialized.replace('"width": 64', '"width": 64, "width": 128', 1))
    assert parse_design(json.dumps(original, sort_keys=True)).reference == parse_design(serialized).reference
    for change in ({"revision": True}, {"revision": 0}, {"schema_version": "2"}, {"html": "<script>"}):
        with pytest.raises(ValueError):
            CreativeDesign.model_validate({**original, **change})
    for canvas in ({"width": 65, "height": 64}, {"width": True, "height": 64}, {"width": 3842, "height": 64}):
        with pytest.raises(ValueError):
            DesignValues.model_validate({"canvas": canvas})
    original["composition"]["frame_count"] = 300
    design = CreativeDesign.model_validate(original)
    with pytest.raises(ValueError, match="pixel-frame"):
        bind_design(design, design.reference, DesignValues.model_validate({"canvas": {"width": 3840, "height": 2160}}))
    with pytest.raises(ValueError):
        DesignValues.model_validate(
            {"overrides": [{"kind": "text", "name": f"slot{i}", "value": "x" * 2048} for i in range(64)]}
        )


def test_font_and_images_share_a_bounded_scene_budget():
    raw = hashlib.shake_256(b"creative font and image budget").digest(256 * 256 * 3)
    out = io.BytesIO()
    Image.frombytes("RGB", (256, 256), raw).save(out, format="PNG")
    source = out.getvalue()
    data = payload()
    data["composition"]["layers"][1].update(ref("green", source))
    data["variables"][2]["default"] = ref("green", source)
    data["variables"][2]["options"] = [ref("green", source)]
    data["variables"][3]["default"] = "dejavu-sans-bold-v1"
    design = CreativeDesign.model_validate(data)
    with pytest.raises(ValueError, match="embedded data budget"):
        compile_design(design, design.reference, resolved_images={"green": source})


def test_design_encoded_budget_applies_before_binding():
    data = payload()
    data["composition"]["layers"] = [
        {
            "kind": "text",
            "id": f"layer{i}",
            "width": 64,
            "height": 64,
            "end_frame": 12,
            "variable": f"word{i}",
        }
        for i in range(64)
    ]
    data["variables"] = [{"kind": "text", "name": f"word{i}", "default": "x" * 2048} for i in range(64)]
    with pytest.raises(ValueError, match="design exceeds encoded size budget"):
        CreativeDesign.model_validate(data)


@pytest.mark.render
def test_bound_font_matches_independent_css_reference(chromium, tmp_path):
    """A reference with declarative CSS font loading detects missing load/add/selection."""
    data = payload()
    data["composition"].update(width=256, height=96, frame_count=1, background="#FFFFFF")
    data["composition"]["layers"] = [
        {
            "id": "title",
            "kind": "text",
            "width": 240,
            "height": 64,
            "font_size": 40,
            "color": "#000000",
            "end_frame": 1,
            "variable": "headline",
            "keyframes": [{"frame": 0, "x": 8, "y": 8}],
        }
    ]
    data["variables"] = [
        {"kind": "text", "name": "headline", "default": "Wm09"},
        {
            "kind": "font",
            "name": "brand_font",
            "layer_ids": ["title"],
            "default": "dejavu-sans-bold-v1",
            "options": ["dejavu-sans-bold-v1"],
        },
    ]
    design = CreativeDesign.model_validate(data)
    scene = compile_design(design, design.reference, still_frame=0)
    # Read the known existing resource directly; do not reuse the production font binder or its HTML/JS.
    font = (Path(creative_spec.__file__).parent.parent / "assets/fonts/DejaVuSans-Bold.ttf").read_bytes()
    assert hashlib.sha256(font).hexdigest() == "e6476c1b80502924294eed40894c5b18e06c181444ca953e5334262df9c27724"
    encoded = base64.b64encode(font).decode("ascii")
    reference = SceneSpec(
        width=256,
        height=96,
        fps=12,
        duration_s=1 / 12,
        html=(
            "<!doctype html><html><head><style>"
            "@font-face{font-family:reference;src:url(data:font/ttf;base64," + encoded + ")}"
            "html,body{margin:0;background:#FFFFFF}"
            "#glyph{position:absolute;left:8px;top:8px;width:240px;height:64px;overflow:hidden;"
            "font-family:reference;font-size:40px;color:#000000;white-space:pre-wrap;overflow-wrap:anywhere;"
            'box-sizing:border-box}</style></head><body><div id="glyph">Wm09</div></body></html>'
        ),
    )
    good, expected = tmp_path / "bound.png", tmp_path / "reference.png"
    render_scene(scene, good, timeout_s=60)
    render_scene(reference, expected, timeout_s=60)
    with Image.open(good) as actual, Image.open(expected) as oracle:
        actual, oracle = actual.convert("RGB"), oracle.convert("RGB")
        assert ImageChops.difference(actual, oracle).getbbox() is None
        assert sum(pixel != (255, 255, 255) for pixel in actual.get_flattened_data()) > 300
        for index, remove in enumerate(("document.fonts.add(font);", "node.style.fontFamily = layer.font_id;")):
            assert remove in scene.html
            broken = scene.model_copy(update={"html": scene.html.replace(remove, "")})
            path = tmp_path / f"missing-font-{index}.png"
            render_scene(broken, path, timeout_s=60)
            with Image.open(path) as result:
                assert ImageChops.difference(result.convert("RGB"), oracle).getbbox() is not None


@pytest.mark.render
def test_real_selected_frames_share_one_version_and_use_bound_font(chromium, tmp_path):
    design = CreativeDesign.model_validate(payload())
    cases = [
        (None, 0, {"green": GREEN}, (64, 64), (12, 12), (255, 0, 0), (0, 255, 0)),
        (variant(), 6, {"magenta": MAGENTA}, (128, 64), (50, 12), (0, 0, 255), (255, 0, 255)),
    ]
    for i, (values, frame, images, size, point, color, logo) in enumerate(cases):
        scene = compile_design(design, design.reference, values, still_frame=frame, resolved_images=images)
        out = tmp_path / f"variant-{i}.png"
        render_scene(scene, out, timeout_s=60)
        with Image.open(out) as result:
            assert result.size == size
            rgb = result.convert("RGB")
            assert rgb.getpixel(point) == color
            assert rgb.getpixel((4, 36)) == logo
            assert rgb.getpixel((62, 28)) == (16, 24, 32)
