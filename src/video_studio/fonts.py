"""Tenant-uploaded caption fonts: validation and storage.

A font is untrusted input parsed by FreeType, so the full check (load it, draw text with it) runs in a separate
Python process with a time limit; a font that crashes or hangs the parser is rejected without touching the API
process. Files are stored under names built from UUIDs only: <data_dir>/tenants/<tenant_id>/fonts/<font_id>.<ext>.
"""

import json
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePath

FORMATS = ("ttf", "otf")
# sfnt version tags: TrueType outlines (0x00010000, or 'true' on old Apple fonts) and CFF outlines ('OTTO').
# WOFF/WOFF2 and TrueType collections ('ttcf') are refused; the renderer draws single TTF/OTF faces only.
MAGIC = (b"\x00\x01\x00\x00", b"true", b"OTTO")
CHECK_TIMEOUT_S = 15
_CHECK = """
import json, sys
from PIL import Image, ImageDraw, ImageFont
font = ImageFont.truetype(sys.argv[1], 64)
img = Image.new("L", (900, 120))
ImageDraw.Draw(img).text((10, 10), "Hamburgefonstiv 0123", font=font, fill=255)
if img.getbbox() is None:
    raise SystemExit("the font draws no visible letters")
family, style = font.getname()
print(json.dumps({"family": family or "", "style": style or ""}))
"""


class FontRejected(ValueError):
    pass


@dataclass(frozen=True)
class CheckedFont:
    format: str
    family: str


def font_path(data_dir: Path, tenant_id: uuid.UUID, font_id: uuid.UUID, fmt: str) -> Path:
    if fmt not in FORMATS:
        raise ValueError(f"unknown font format {fmt!r}")
    return data_dir / "tenants" / str(uuid.UUID(str(tenant_id))) / "fonts" / f"{uuid.UUID(str(font_id))}.{fmt}"


def font_key(tenant_id: uuid.UUID, font_id: uuid.UUID) -> str:
    """Object-store key of an uploaded font (S3 storage). Built from UUIDs only."""
    return f"tenants/{uuid.UUID(str(tenant_id))}/fonts/{uuid.UUID(str(font_id))}"


def clean_name(name: str) -> str:
    return " ".join(name.split())[:100]


def check_font(data: bytes, filename: str, max_bytes: int) -> CheckedFont:
    """Validate an uploaded font: extension, size, sfnt magic bytes, then load and draw it in a subprocess."""
    ext = PurePath(filename).suffix.lower().lstrip(".")
    if ext not in FORMATS:
        raise FontRejected("only .ttf and .otf fonts are accepted")
    if not data:
        raise FontRejected("the font file is empty")
    if len(data) > max_bytes:
        raise FontRejected(f"the font is {len(data)} bytes; the limit is {max_bytes} bytes")
    if data[:4] not in MAGIC:
        raise FontRejected("not a TrueType or OpenType font (WOFF, WOFF2 and font collections are not accepted)")
    with tempfile.TemporaryDirectory(prefix="vs-font-") as tmp:
        path = Path(tmp) / f"font.{ext}"
        path.write_bytes(data)
        try:
            proc = subprocess.run(
                [sys.executable, "-I", "-c", _CHECK, str(path)],
                capture_output=True,
                timeout=CHECK_TIMEOUT_S,
                cwd=tmp,
            )
        except subprocess.TimeoutExpired as exc:
            raise FontRejected("the font took too long to load") from exc
    if proc.returncode != 0:
        raise FontRejected("the font could not be loaded or draws no letters")
    try:
        meta = json.loads(proc.stdout.decode().strip().splitlines()[-1])
    except (ValueError, IndexError) as exc:
        raise FontRejected("the font could not be loaded") from exc
    family = " ".join(f"{meta.get('family', '')} {meta.get('style', '')}".split())[:200]
    return CheckedFont(format=ext, family=family or "Unnamed font")
