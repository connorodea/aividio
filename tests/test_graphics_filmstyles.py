"""Tests for the `filmstyles` graphics template scene pack (`video_studio.graphics.templates.filmstyles`)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from video_studio.graphics import render as gfx_render
from video_studio.graphics.scene import TEMPLATE_NAMES, SceneSpec
from video_studio.graphics.templates.filmstyles import (
    STYLE_NAMES,
    STYLES,
    build_filmstyle_scene,
    list_filmstyles,
    render_document,
    resolve_palette,
    validate_filmstyle_params,
)


def test_filmstyles_registered_as_graphics_template_not_motion_engine() -> None:
    assert "filmstyles" in TEMPLATE_NAMES
    assert len(STYLE_NAMES) == 12
    assert importlib.util.find_spec("video_studio.motion") is None

    items = list_filmstyles()
    assert len(items) == 12
    for item in items:
        assert item["id"] in STYLES
        assert item["summary"].strip()
        assert "MIT" in item["license"]
        assert "bg" in item["default_palette"]


def test_filmstyles_validation_and_palette_overrides() -> None:
    first = STYLE_NAMES[0]
    validate_filmstyle_params({"style": first, "title": "Hello", "lines": ["One", "Two"]})

    pal_list = resolve_palette(first, ["#111111", "#ffffff", "#ff0055"])
    assert pal_list["bg"] == "#111111"
    assert pal_list["fg"] == "#ffffff"
    assert pal_list["accent"] == "#ff0055"

    pal_dict = resolve_palette(first, {"paper": "#f5f0e6", "ink": "#1a1a1a"})
    assert pal_dict["bg"] == "#f5f0e6"
    assert pal_dict["fg"] == "#1a1a1a"

    with pytest.raises(ValueError, match="style"):
        validate_filmstyle_params({"style": "unknown-style", "title": "Hello", "lines": ["A"]})
    with pytest.raises(ValueError, match="title"):
        validate_filmstyle_params({"style": first, "title": "   ", "lines": ["A"]})
    with pytest.raises(ValueError, match="unknown"):
        validate_filmstyle_params({"style": first, "title": "Hello", "lines": ["A"], "extra": 1})
    with pytest.raises(ValueError, match="palette"):
        validate_filmstyle_params(
            {"style": first, "title": "Hello", "lines": ["A"], "palette": ["not-a-color", "#fff"]}
        )


@pytest.mark.parametrize("style_id", STYLE_NAMES)
def test_every_filmstyle_compiles_sandbox_safe_document(style_id: str) -> None:
    spec = build_filmstyle_scene(
        style=style_id,
        title="Signal vs Noise",
        lines=["Step one", "Step two"],
        duration_s=2.0,
        width=540,
        height=960,
        fps=24,
    )
    assert isinstance(spec, SceneSpec)
    assert spec.template == "filmstyles"
    assert spec.html is None

    raw_html = render_document(spec)
    assert "window.__vsSeek" in raw_html
    assert "Signal vs Noise" in raw_html
    assert "http://" not in raw_html and "https://" not in raw_html

    sandboxed = gfx_render._document(spec)
    assert "Content-Security-Policy" in sandboxed
    assert "connect-src 'none'" in sandboxed
    assert "window.__vsSeekFrame" in sandboxed


def test_filmstyles_optional_chromium_render(tmp_path: Path) -> None:
    ok, reason = gfx_render.browser_status()
    if not ok:
        pytest.skip(f"Chromium unavailable in this environment: {reason}")
    spec = build_filmstyle_scene(
        style=STYLE_NAMES[0],
        title="Test Card",
        lines=["Deterministic frame"],
        duration_s=0.1,
        width=320,
        height=180,
        fps=10,
    )
    out = tmp_path / "filmstyle.png"
    res = gfx_render.render_scene(spec, out)
    assert res.path == out and out.is_file() and out.stat().st_size > 200
