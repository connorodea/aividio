"""Rig manifest: one layered SVG character the renderer can pose (VS-14-002).

The models mirror ``$defs/rig_manifest`` in ``docs/animation-studio/pipeline/contracts.schema.json``.
``check_rig`` is the code gate of the ``rig_build`` stage: it runs before a person sees a pose sheet and lists every
way the manifest and the SVG disagree.

How a rig is posed: each part is an SVG element (normally a ``<g>``) with the part's id. A pose rotates that element
about the part's pivot. Pivots are in view-box units with the character at rest. A child part must be nested inside
its parent's element, so the child turns with the parent and its pivot still holds.
"""

from __future__ import annotations

import hashlib
import json
import re
import xml.etree.ElementTree as ET  # noqa: S405 - parse_svg_ids refuses DOCTYPE and ENTITY before parsing
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

RigId = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{1,63}$")]
Sha256 = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
Pair = tuple[float, float]

REQUIRED_MOUTHS = ("A", "B", "C", "D", "E", "F", "X")
OPTIONAL_MOUTHS = ("G", "H")
_FORBIDDEN_XML = re.compile(r"<!(DOCTYPE|ENTITY)", re.IGNORECASE)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RigFile(_Strict):
    path: str
    sha256: Sha256


class RigPart(_Strict):
    id: RigId
    parent: str | None
    pivot: Pair
    rotate_deg: Pair = Field(description="Allowed [min, max] rotation. The renderer clamps to it.")


class RigMouths(_Strict):
    """Element id for each mouth shape. Keys are the Rhubarb Lip Sync shape names."""

    A: str
    B: str
    C: str
    D: str
    E: str
    F: str
    G: str | None = None
    H: str | None = None
    X: str

    def ids(self) -> dict[str, str]:
        return {k: v for k, v in self.model_dump().items() if v is not None}


class RigEyes(_Strict):
    open: str
    closed: str
    pupils: str | None = None

    def ids(self) -> dict[str, str]:
        return {k: v for k, v in self.model_dump().items() if v is not None}


class RigRights(_Strict):
    basis: Literal["original", "licensed", "public_domain"]
    record_id: str = Field(min_length=3)
    human_checked: bool


class RigManifest(_Strict):
    character_id: RigId
    version: int = Field(ge=1)
    svg: RigFile
    view_box: tuple[float, float, float, float]
    parts: list[RigPart] = Field(min_length=3)
    mouths: RigMouths
    eyes: RigEyes
    pose_sheet: RigFile
    rights: RigRights

    def to_contract(self) -> dict:
        """The manifest as the JSON the contract schema accepts (optional ids that are unset are left out)."""
        return self.model_dump(mode="json", exclude_none=True) | {
            "parts": [p.model_dump(mode="json") for p in self.parts]
        }


class SvgParseError(ValueError):
    """The SVG text is not well-formed XML, or it declares a DOCTYPE or an entity."""


def _parse_svg(svg_text: str) -> ET.Element:
    if _FORBIDDEN_XML.search(svg_text):
        raise SvgParseError("the SVG declares a DOCTYPE or an entity, which a rig may not use")
    try:
        return ET.fromstring(svg_text)  # noqa: S314 - DOCTYPE and ENTITY are refused above
    except ET.ParseError as exc:
        raise SvgParseError(f"the SVG is not well-formed XML: {exc}") from exc


def _ids_with_ancestors(root: ET.Element) -> dict[str, tuple[str, ...]]:
    found: dict[str, tuple[str, ...]] = {}

    def walk(node: ET.Element, ancestors: tuple[str, ...]) -> None:
        node_id = node.get("id")
        if node_id is not None:
            found.setdefault(node_id, ancestors)
            ancestors = (node_id, *ancestors)
        for child in node:
            walk(child, ancestors)

    walk(root, ())
    return found


def parse_svg_ids(svg_text: str) -> dict[str, tuple[str, ...]]:
    """Map every element id in the SVG to the ids of its ancestors, nearest first."""
    return _ids_with_ancestors(_parse_svg(svg_text))


def _svg_view_box(root: ET.Element) -> tuple[float, ...] | None:
    try:
        numbers = tuple(float(n) for n in re.split(r"[\s,]+", (root.get("viewBox") or "").strip()))
    except ValueError:
        return None
    return numbers if len(numbers) == 4 else None


def check_rig(manifest: RigManifest, svg_text: str) -> list[str]:
    """Every way the manifest and the SVG disagree, as plain sentences. An empty list means the rig can be posed."""
    try:
        root = _parse_svg(svg_text)
    except SvgParseError as exc:
        return [str(exc)]
    svg_ids = _ids_with_ancestors(root)
    out: list[str] = []
    # Pivots are in view-box units, so they mean nothing unless both files name the same box.
    drawn = _svg_view_box(root)
    if drawn is None:
        out.append("the SVG root has no viewBox with four numbers")
    elif drawn != tuple(manifest.view_box):
        box = " ".join(f"{n:g}" for n in drawn)
        out.append(f"view_box {' '.join(f'{n:g}' for n in manifest.view_box)} differs from the SVG viewBox {box}")
    part_ids = [p.id for p in manifest.parts]
    out += [f"part id {i} is used twice" for i in sorted({i for i in part_ids if part_ids.count(i) > 1})]
    known = set(part_ids)
    min_x, min_y, width, height = manifest.view_box
    if width <= 0 or height <= 0:
        out.append(f"view_box width and height must be above zero, got {width:g} x {height:g}")
    for part in manifest.parts:
        in_svg = part.id in svg_ids
        if not in_svg:
            out.append(f"part {part.id}: no element with this id in the SVG")
        if part.parent is not None:
            if part.parent == part.id:
                out.append(f"part {part.id}: is its own parent")
            elif part.parent not in known:
                out.append(f"part {part.id}: parent {part.parent} is not a part")
            elif in_svg and part.parent in svg_ids and part.parent not in svg_ids[part.id]:
                out.append(f"part {part.id}: its SVG element is not inside the element of its parent {part.parent}")
        x, y = part.pivot
        if not (min_x <= x <= min_x + width and min_y <= y <= min_y + height):
            out.append(f"part {part.id}: pivot ({x:g}, {y:g}) is outside the view box")
        low, high = part.rotate_deg
        if low > high:
            out.append(f"part {part.id}: rotate_deg minimum {low:g} is above maximum {high:g}")
    for shape, element_id in manifest.mouths.ids().items():
        if element_id not in svg_ids:
            out.append(f"mouth {shape}: no element with id {element_id} in the SVG")
    for state, element_id in manifest.eyes.ids().items():
        if element_id not in svg_ids:
            out.append(f"eyes {state}: no element with id {element_id} in the SVG")
    return out


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


RIGS_DIR = Path(__file__).resolve().parent / "rigs"


def rig_ids() -> list[str]:
    """The character ids of the rigs that ship in this package."""
    return sorted(p.parent.name for p in RIGS_DIR.glob("*/rig.json"))


def load_rig(rig_dir: Path) -> tuple[RigManifest, str]:
    """Read ``rig.json`` and the SVG it names. Raises ValueError when the rig does not pass ``check_rig``."""
    manifest = RigManifest.model_validate(json.loads((rig_dir / "rig.json").read_text(encoding="utf-8")))
    svg_text = (rig_dir / manifest.svg.path).read_text(encoding="utf-8")
    problems = check_rig(manifest, svg_text)
    if problems:
        raise ValueError(f"rig {manifest.character_id} is broken: " + "; ".join(problems))
    return manifest, svg_text
