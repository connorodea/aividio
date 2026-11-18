"""One-shot Inter font installer.

Downloads the Inter v4 release zip from GitHub, extracts the TTF weights
needed by the typography pipeline (Regular, Bold, Black), drops them into
./fonts. Idempotent — skip-on-exists unless --force.
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import httpx

from .fonts import REPO_FONTS

INTER_ZIP_URL = "https://github.com/rsms/inter/releases/download/v4.0/Inter-4.0.zip"

WEIGHT_FILES = {
    "Inter-Regular.ttf": "Inter Hinted for Windows/Desktop/Inter-Regular.ttf",
    "Inter-Bold.ttf": "Inter Hinted for Windows/Desktop/Inter-Bold.ttf",
    "Inter-Black.ttf": "Inter Hinted for Windows/Desktop/Inter-Black.ttf",
}

# Fallback paths within the zip — older release layouts used flat dirs.
FALLBACK_PATHS = {
    "Inter-Regular.ttf": ["Inter Desktop/Inter-Regular.ttf", "Inter-Regular.ttf"],
    "Inter-Bold.ttf": ["Inter Desktop/Inter-Bold.ttf", "Inter-Bold.ttf"],
    "Inter-Black.ttf": ["Inter Desktop/Inter-Black.ttf", "Inter-Black.ttf"],
}


def _find_member(zf: zipfile.ZipFile, target: str, candidates: list[str]) -> str | None:
    names = set(zf.namelist())
    if target in names:
        return target
    for c in candidates:
        if c in names:
            return c
    # Last resort: any member whose basename matches
    basename = Path(target).name
    for member in names:
        if Path(member).name == basename:
            return member
    return None


def install_inter(*, force: bool = False) -> list[str]:
    """Returns the list of font filenames actually written to disk."""
    REPO_FONTS.mkdir(parents=True, exist_ok=True)

    needed = []
    for filename in WEIGHT_FILES:
        target = REPO_FONTS / filename
        if force or not target.exists():
            needed.append(filename)

    if not needed:
        return []

    with httpx.Client(timeout=60, follow_redirects=True) as client:
        response = client.get(INTER_ZIP_URL)
        response.raise_for_status()
        archive = response.content

    written: list[str] = []
    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        for filename in needed:
            preferred = WEIGHT_FILES[filename]
            member = _find_member(zf, preferred, FALLBACK_PATHS[filename])
            if member is None:
                raise RuntimeError(
                    f"Could not locate {filename} inside Inter release zip; "
                    f"the release layout may have changed."
                )
            data = zf.read(member)
            (REPO_FONTS / filename).write_bytes(data)
            written.append(filename)
    return written
