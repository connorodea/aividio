from __future__ import annotations

from .base import TextTemplate
from .bottom_subtitle import BOTTOM_SUBTITLE
from .centered import CENTERED
from .editorial import EDITORIAL
from .headline_bottom import HEADLINE_BOTTOM
from .headline_top import HEADLINE_TOP
from .quote_block import QUOTE_BLOCK

REGISTRY: dict[str, TextTemplate] = {
    tpl.name: tpl
    for tpl in [EDITORIAL, HEADLINE_TOP, CENTERED, BOTTOM_SUBTITLE, HEADLINE_BOTTOM, QUOTE_BLOCK]
}


def get(name: str) -> TextTemplate:
    if name not in REGISTRY:
        available = ", ".join(sorted(REGISTRY))
        raise KeyError(f"Unknown template '{name}'. Available: {available}")
    return REGISTRY[name]


def names() -> list[str]:
    return sorted(REGISTRY)
