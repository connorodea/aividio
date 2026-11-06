"""A tenant's own B-roll clips, searched before stock.

Clips live in `<data_dir>/tenants/<tenant>/assets/`. A clip is found by tags: the words in its file name, plus an
optional `<name>.json` sidecar with `tags`, `license` and `author`. No match raises LookupError so `chain_fetch`
moves on to the next source (stock); the clip is used in place and never copied or modified.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Final

from video_studio.providers.base import MediaResult
from video_studio.timeline import Provenance

VIDEO_SUFFIXES: Final = frozenset({".mp4", ".mov", ".webm", ".mkv"})
Fetch = Callable[[str, int, Path], MediaResult]


def library_dir(data_dir: Path, tenant_id: uuid.UUID) -> Path:
    return data_dir / "tenants" / str(tenant_id) / "assets"


def _tokens(text: str) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", text.lower()) if t}


def _sidecar(clip: Path) -> dict:
    try:
        data = json.loads(clip.with_suffix(".json").read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _stem(word: str) -> str:
    return word[:-1] if len(word) > 3 and word.endswith("s") else word


def library_fetch(directory: Path) -> Fetch | None:
    """Fetch that returns the best-tagged clip in `directory`; None when it holds no video."""
    if not directory.is_dir():
        return None
    clips = sorted(p for p in directory.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_SUFFIXES)
    if not clips:
        return None

    def fetch(query: str, index: int, out_dir: Path) -> MediaResult:
        wanted = {_stem(t) for t in _tokens(query)}
        best: tuple[int, Path, dict] | None = None
        for clip in clips:
            meta = _sidecar(clip)
            tags = _tokens(clip.stem)
            for tag in meta.get("tags") or []:
                tags |= _tokens(str(tag))
            score = len(wanted & {_stem(t) for t in tags})
            if score > (best[0] if best else 0):
                best = (score, clip, meta)
        if best is None:
            raise LookupError(f"no clip in the asset library matches {query!r}")
        _, clip, meta = best
        prov = Provenance(
            source="tenant-library",
            license=str(meta.get("license") or "tenant-owned"),
            author=meta.get("author"),
        )
        return MediaResult(clip, "video", prov)

    return fetch


def chain_fetch(*fetches: Fetch | None) -> Fetch | None:
    """Try each source in order; the first that returns wins. All failing re-raises the last error."""
    sources = [f for f in fetches if f is not None]
    if not sources:
        return None

    def fetch(query: str, index: int, out_dir: Path) -> MediaResult:
        error: Exception | None = None
        for source in sources:
            try:
                return source(query, index, out_dir)
            except Exception as exc:  # noqa: BLE001 - any failure means "try the next source"
                error = exc
        assert error is not None
        raise error

    return fetch
