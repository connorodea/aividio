from __future__ import annotations

from .anime import ANIME
from .base import StylePack
from .cinematic import CINEMATIC
from .dark import DARK
from .minimalist import MINIMALIST
from .nature import NATURE
from .neon import NEON
from .renaissance import RENAISSANCE
from .retro import RETRO

REGISTRY: dict[str, StylePack] = {
    pack.name: pack
    for pack in [ANIME, CINEMATIC, RENAISSANCE, MINIMALIST, RETRO, DARK, NEON, NATURE]
}


def get(name: str) -> StylePack:
    if name not in REGISTRY:
        available = ", ".join(sorted(REGISTRY))
        raise KeyError(f"Unknown style '{name}'. Available: {available}")
    return REGISTRY[name]


def names() -> list[str]:
    return sorted(REGISTRY)
