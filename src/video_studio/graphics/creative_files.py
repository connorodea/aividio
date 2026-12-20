"""Local file admission for saved designs and reusable layer groups."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .creative_design import CreativeDesign


def read_bounded_file(path: Path, limit: int, label: str) -> bytes:
    if not path.is_file():
        raise ValueError(f"{label} must be a regular local file")
    with path.open("rb") as source:
        data = source.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{label} exceeds {limit} bytes")
    return data


def load_design_file(path: Path) -> CreativeDesign:
    """Resolve hash-pinned layer groups within the template folder before native validation."""
    from .creative_design import CreativeDesign, parse_json_object
    from .creative_spec import MAX_LAYERS, MAX_SPEC_BYTES

    root = path.resolve().parent
    source = read_bounded_file(path, MAX_SPEC_BYTES, "design")
    design = parse_json_object(source, MAX_SPEC_BYTES)
    composition = design.get("composition")
    layers = composition.get("layers") if isinstance(composition, dict) else None
    if not isinstance(layers, list):
        return CreativeDesign.model_validate(design)
    if len(layers) > MAX_LAYERS:
        raise ValueError("too many design layers")
    expanded = []
    remaining = MAX_SPEC_BYTES
    for entry in layers:
        if isinstance(entry, dict) and "use" in entry:
            if set(entry) != {"use", "sha256"} or not isinstance(entry["use"], str):
                raise ValueError("element references require use and sha256")
            relative = Path(entry["use"])
            element = (root / relative).resolve()
            if relative.is_absolute() or not element.is_relative_to(root) or element.suffix.lower() != ".json":
                raise ValueError("element must be a local JSON file within the design directory")
            payload = read_bounded_file(element, remaining, "element")
            remaining -= len(payload)
            if hashlib.sha256(payload).hexdigest() != entry["sha256"]:
                raise ValueError(f"element digest mismatch: {relative}")
            group = parse_json_object(payload, MAX_SPEC_BYTES)
            if set(group) != {"layers"} or not isinstance(group["layers"], list) or not group["layers"]:
                raise ValueError("element must contain a nonempty layers array")
            expanded.extend(group["layers"])
        else:
            expanded.append(entry)
        if len(expanded) > MAX_LAYERS:
            raise ValueError("too many expanded design layers")
    composition["layers"] = expanded
    return CreativeDesign.model_validate(design)
