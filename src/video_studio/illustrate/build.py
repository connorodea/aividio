"""Wrap a validated SVG fragment with the definitions for a bundled kit."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from functools import cache
from importlib.resources import files

from video_studio.illustrate.sanitize import SVG_NS, ExpansionCost, kit_expansions, sanitize_fragment

_MAX_CANVAS_DIMENSION = 3840
_MAX_CANVAS_PIXELS = 8_300_000


@cache
def _doodle_kit() -> tuple[str, Mapping[str, ExpansionCost]]:
    defs = files("video_studio.illustrate").joinpath("kit", "doodle", "kit_defs.svg").read_text(encoding="utf-8")
    return defs, kit_expansions(defs)


def validate_canvas(width: int, height: int) -> None:
    if any(type(dimension) is not int or dimension <= 0 for dimension in (width, height)):
        raise ValueError("canvas dimensions must be positive integers")
    if max(width, height) > _MAX_CANVAS_DIMENSION or width * height > _MAX_CANVAS_PIXELS:
        raise ValueError("canvas exceeds 3840 pixels per side or 8.3 megapixels")


def compose_scene(fragment: str, *, canvas: tuple[int, int] = (1920, 1080), kit: str = "doodle") -> str:
    """Compose a standalone SVG on a canvas measured in pixels."""
    if kit != "doodle":
        raise ValueError("unknown illustration kit")
    width, height = canvas
    validate_canvas(width, height)
    defs, expansions = _doodle_kit()
    safe_fragment = sanitize_fragment(fragment, kit=expansions)
    return (
        f'<svg xmlns="{SVG_NS}" width="{width}" height="{height}" viewBox="0 0 {width} {height}">'
        f"{defs}{safe_fragment}</svg>"
    )


def scene_digest(svg: str) -> str:
    """Return the SHA-256 hex digest of the scene's UTF-8 bytes."""
    return hashlib.sha256(svg.encode("utf-8")).hexdigest()
