"""Tests for the `pixelfx` graphics template scene pack (`video_studio.graphics.templates.pixelfx`)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import jsonschema
import pytest

from video_studio.graphics import render as gfx_render
from video_studio.graphics.scene import TEMPLATE_NAMES, SceneSpec
from video_studio.graphics.templates import pixelfx


def test_pixelfx_registered_as_graphics_template_and_notices_intact() -> None:
    assert "pixelfx" in TEMPLATE_NAMES
    assert set(pixelfx.PIXELFX_TEMPLATE_IDS) == {"pixel_title", "pixel_scene", "pixel_transition"}
    assert importlib.util.find_spec("video_studio.motion") is None

    # Vendored MIT license and notice files must be present; non-MIT Patch Pixel font must be absent.
    assert pixelfx.LICENSE_FILE.is_file()
    assert "MIT License" in pixelfx.LICENSE_FILE.read_text(encoding="utf-8")
    assert pixelfx.NOTICE_FILE.is_file()
    assert not list(pixelfx.ASSETS_DIR.rglob("*.ttf"))
    assert not list(pixelfx.ASSETS_DIR.rglob("*.otf"))
    assert not list(pixelfx.ASSETS_DIR.rglob("*.woff*"))

    # Confirm pixel_magnifier_v1.js remains distinct and intact.
    assert (gfx_render.TEMPLATE_DIR / "pixel_magnifier_v1.js").is_file()

    for tpl in pixelfx.list_pixelfx_templates():
        assert tpl["id"] in pixelfx.PIXELFX_TEMPLATE_IDS
        assert tpl["summary"].strip()
        jsonschema.Draft7Validator.check_schema(tpl["params"])


def test_pixelfx_validation_errors() -> None:
    with pytest.raises(ValueError, match="template"):
        pixelfx.validate_pixelfx_spec({"template": "unknown"})
    with pytest.raises(ValueError, match="title"):
        pixelfx.validate_pixelfx_spec({"template": "pixel_title", "params": {}})
    with pytest.raises(ValueError, match="even integer"):
        pixelfx.validate_pixelfx_spec({"template": "pixel_title", "params": {"title": "HI"}, "width": 321})
    with pytest.raises(ValueError, match="sprites"):
        pixelfx.validate_pixelfx_spec({"template": "pixel_scene", "params": {"sprites": [{"kind": "dragon"}]}})
    with pytest.raises(ValueError, match="style"):
        pixelfx.validate_pixelfx_spec({"template": "pixel_transition", "params": {"style": "not_a_wipe"}})


def test_pixelfx_compiles_all_templates_without_remote_fetches() -> None:
    specs = [
        pixelfx.build_pixelfx_scene(
            effect_template="pixel_title",
            params={"title": "LEVEL UP", "subtitle": "STAGE 1", "effect": "fireflies", "animation": "bounce"},
            width=320,
            height=180,
            fps=15,
            duration_s=1.0,
        ),
        pixelfx.build_pixelfx_scene(
            effect_template="pixel_scene",
            params={
                "backdrop": "ground",
                "weather": "snow",
                "sprites": [{"kind": "campfire", "x": 0.5, "y": 0.78}, {"kind": "hero", "x": 0.3, "y": 0.78}],
            },
            width=320,
            height=180,
            fps=15,
            duration_s=1.0,
        ),
        pixelfx.build_pixelfx_scene(
            effect_template="pixel_transition",
            params={"style": "diamond_wipe", "from_backdrop": "sky", "to_backdrop": "dark"},
            width=320,
            height=180,
            fps=15,
            duration_s=1.0,
        ),
    ]

    for spec in specs:
        assert isinstance(spec, SceneSpec)
        assert spec.template == "pixelfx"
        assert spec.html is None

        raw_html = pixelfx.render_document(spec)
        assert 'type="importmap"' in raw_html
        assert "data:text/javascript;base64," in raw_html
        assert "window.__vsSeek" in raw_html
        assert "fetch(" not in raw_html

        sandboxed = gfx_render._document(spec)
        assert "Content-Security-Policy" in sandboxed
        assert "connect-src 'none'" in sandboxed
        assert "window.__vsSeekFrame" in sandboxed


def test_pixelfx_optional_chromium_render(tmp_path: Path) -> None:
    ok, reason = gfx_render.browser_status()
    if not ok:
        pytest.skip(f"Chromium unavailable in this environment: {reason}")
    spec = pixelfx.build_pixelfx_scene(
        effect_template="pixel_title",
        params={"title": "HI", "effect": "none"},
        width=320,
        height=180,
        fps=10,
        duration_s=0.1,
    )
    out = tmp_path / "pixelfx.png"
    res = gfx_render.render_scene(spec, out)
    assert res.path == out and out.is_file() and out.stat().st_size > 200
