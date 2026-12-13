"""Bundled HTML/JS graphics templates and declarative scene packs for `video_studio.graphics.render`."""

from __future__ import annotations

from video_studio.graphics.templates.filmstyles import (
    STYLE_NAMES as FILMSTYLE_NAMES,
)
from video_studio.graphics.templates.filmstyles import (
    build_filmstyle_scene,
    list_filmstyles,
)
from video_studio.graphics.templates.pixelfx import (
    PIXELFX_TEMPLATE_IDS,
    build_pixelfx_scene,
    list_pixelfx_templates,
)

__all__ = [
    "FILMSTYLE_NAMES",
    "PIXELFX_TEMPLATE_IDS",
    "build_filmstyle_scene",
    "build_pixelfx_scene",
    "list_filmstyles",
    "list_pixelfx_templates",
]
