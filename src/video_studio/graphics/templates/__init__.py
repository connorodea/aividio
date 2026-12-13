"""Bundled HTML/JS graphics templates and declarative scene packs for `video_studio.graphics.render`."""

from __future__ import annotations

from video_studio.graphics.templates.diagram import (
    DIAGRAM_KINDS,
    build_diagram_scene,
    list_diagram_kinds,
)
from video_studio.graphics.templates.filmstyles import (
    STYLE_NAMES as FILMSTYLE_NAMES,
)
from video_studio.graphics.templates.filmstyles import (
    build_filmstyle_scene,
    list_filmstyles,
)
from video_studio.graphics.templates.kinetic_text import (
    LAYOUTS as KINETIC_TEXT_LAYOUTS,
)
from video_studio.graphics.templates.kinetic_text import (
    build_kinetic_text_scene,
    list_kinetic_layouts,
)
from video_studio.graphics.templates.pixelfx import (
    PIXELFX_TEMPLATE_IDS,
    build_pixelfx_scene,
    list_pixelfx_templates,
)

__all__ = [
    "DIAGRAM_KINDS",
    "FILMSTYLE_NAMES",
    "KINETIC_TEXT_LAYOUTS",
    "PIXELFX_TEMPLATE_IDS",
    "build_diagram_scene",
    "build_filmstyle_scene",
    "build_kinetic_text_scene",
    "build_pixelfx_scene",
    "list_diagram_kinds",
    "list_filmstyles",
    "list_kinetic_layouts",
    "list_pixelfx_templates",
]
