"""Validate the doodle character's scene structure against one episode sheet."""

from __future__ import annotations

import math
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal, Protocol, get_args
from xml.etree.ElementTree import Element

from PIL import ImageColor
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationInfo,
    field_validator,
    model_validator,
)

from video_studio.illustrate.build import _doodle_kit
from video_studio.illustrate.sanitize import _NUMBER, UnsafeSvgError, _style_declarations, parse_fragment

_KIT_STROKE = "#1d1d1d"
_KIT_OUTLINE_WIDTH = "7"
_INITIAL_PAINT = {"fill": "black", "stroke": "none", "stroke-width": "1"}
_STYLE = (*_INITIAL_PAINT, "transform", "vector-effect")
_MOVETO = re.compile(rf"^\s*M\s*({_NUMBER})\s*,?\s*({_NUMBER})")
_LENGTH = re.compile(rf"({_NUMBER})(?:px)?")
_TRANSFORM = re.compile(r"(?<![a-z0-9_-])([a-z]+)\(([^()]*)\)", re.IGNORECASE)

PaletteColor = Literal[
    "#d49a5a",
    "#a3a3a3",
    "#9fbf9a",
    "#e0857a",
    "#c98d92",
    "#b9a6dc",
    "#a8dcc4",
    "#f4c19c",
    "#f4f1ea",
    "#7fa7e0",
    "#f08a9b",
    "#ffd95a",
    "#8fc79a",
    "#e0525e",
]


def _array_to_tuple(value: object) -> object:
    # Cast validates Python dictionaries decoded from JSON as well as raw JSON.
    return tuple(value) if isinstance(value, list) else value


ComponentIds = Annotated[tuple[str, ...], BeforeValidator(_array_to_tuple)]
PaletteColors = Annotated[tuple[PaletteColor, ...], BeforeValidator(_array_to_tuple)]


def _component_ids(prefix: str) -> tuple[str, ...]:
    return tuple(name for name in _doodle_kit()[1] if name.startswith(prefix))


class StrokeWidth(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    min: float = Field(gt=0, allow_inf_nan=False)
    max: float = Field(gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def _ordered(self) -> StrokeWidth:
        if self.min > self.max:
            raise ValueError("stroke_width min must be at most max")
        return self


class CharacterSheet(BaseModel):
    """Allowed kit components and reference styling for the episode's doodle character."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    character_id: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{1,63}$")]
    display_name: str = Field(min_length=1)
    heads: ComponentIds = Field(min_length=1)
    bodies: ComponentIds
    # The reference format keeps the face and line style fixed but varies clothing between close-ups,
    # so a sheet allows a set of shirt colours (all from the style palette).
    shirt_fills: PaletteColors = Field(min_length=1)
    accent: PaletteColor
    stroke: Annotated[str, StringConstraints(pattern=r"^#[0-9a-fA-F]{6}$")]
    stroke_width: StrokeWidth
    glasses: bool | None = None
    props: ComponentIds | None = None

    @field_validator("shirt_fills")
    @classmethod
    def _unique_fills(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(values)) != len(values):
            raise ValueError("shirt_fills must not repeat a colour")
        return values

    @field_validator("heads", "bodies", "props")
    @classmethod
    def _known_ids(cls, values: tuple[str, ...] | None, info: ValidationInfo) -> tuple[str, ...] | None:
        prefix = {"heads": "head-", "bodies": "body-", "props": "prop-"}[info.field_name]
        allowed = _component_ids(prefix)
        for value in values or ():
            if value not in allowed:
                raise ValueError(f"unknown doodle kit ID {value!r} in {info.field_name}")
        return values


def default_sheet() -> CharacterSheet:
    """The prototype narrator, with every kit expression and pose available."""
    return CharacterSheet(
        character_id="narrator",
        display_name="Narrator",
        heads=_component_ids("head-"),
        bodies=_component_ids("body-"),
        shirt_fills=get_args(PaletteColor),
        accent="#7fa7e0",
        stroke=_KIT_STROKE,
        stroke_width=StrokeWidth(min=6, max=8),
    )


@dataclass(frozen=True, slots=True)
class CharacterReport:
    violations: tuple[str, ...]

    @property
    def passed(self) -> bool:
        return not self.violations


@dataclass(frozen=True, slots=True)
class EpisodeLockReport:
    scenes: Mapping[str, CharacterReport]

    @property
    def passed(self) -> bool:
        return all(scene.passed for scene in self.scenes.values())


def _style(node: Element) -> dict[str, str]:
    values = {name: node.attrib[name].strip().lower() for name in _STYLE if name in node.attrib}
    important = set()
    for name, value in _style_declarations(node.get("style", "")):
        if name in _STYLE:
            value = value.strip().lower()
            if re.search(r"!\s*important$", value):
                important.add(name)
                values[name] = value[: value.rindex("!")].rstrip()
            elif name not in important:
                values[name] = value
    return values


def _length(value: str) -> float | None:
    if len(value) > 64:
        return None
    match = _LENGTH.fullmatch(value)
    return float(match[1]) if match else None


def _color(value: str) -> str:
    if len(value) > 100:
        return value
    color = value
    if color.startswith("rgb(") and color.endswith(")") and "," not in color and "/" not in color:
        color = "rgb(" + ",".join(color[4:-1].split()) + ")"
    try:
        red, green, blue, alpha = ImageColor.getcolor(color, "RGBA")
    except ValueError:
        return value
    return f"#{red:02x}{green:02x}{blue:02x}" if alpha == 255 else value


def _excerpt(value: str) -> str:
    # One shared declaration can appear in thousands of expanded uses.
    return value if len(value) <= 64 else value[:61] + "..."


def _paint(inherited: dict[str, str], style: Mapping[str, str]) -> dict[str, str]:
    paint = inherited.copy()
    for name, initial in _INITIAL_PAINT.items():
        if (value := style.get(name)) is not None and value not in {"inherit", "unset"}:
            paint[name] = initial if value == "initial" else value
    return paint


def _scaled_by(transform: str) -> float | None:
    """Get the uniform scale of the brief's group transforms, when available."""
    scale = 1.0
    for name, arguments in _TRANSFORM.findall(transform):
        if name in {"translate", "translatex", "translatey", "rotate"}:
            continue
        parts = re.split(r"[\s,]+", arguments.strip())
        if name != "scale" or len(parts) > 2 or any(not re.fullmatch(_NUMBER, p) for p in parts):
            return None
        factors = [abs(float(p)) for p in parts]
        if factors[0] != factors[-1] or not math.isfinite(factors[0]):
            return None
        scale *= factors[0]
    return scale


def _bust_path(node: Element, style: Mapping[str, str]) -> bool:
    # The recipe begins below the head and closes the outlined shoulder shape.
    path = node.get("d", "")
    move = _MOVETO.match(path)
    return bool(
        move
        and abs(float(move[1])) <= 160
        and 0 < float(move[2]) <= 320
        and path.rstrip().endswith(("z", "Z"))
        and not style.get("transform")
    )


def _stroke_violations(
    label: str, paint: Mapping[str, str], sheet: CharacterSheet, *, kit: bool, scale: float = 1.0
) -> Iterator[str]:
    stroke = paint.get("stroke", _KIT_STROKE if kit else "none")
    if _color(stroke) != sheet.stroke.lower():
        yield f"{label} stroke {_excerpt(stroke)} must be {sheet.stroke}"
    raw_width = paint.get("stroke-width", _KIT_OUTLINE_WIDTH if kit else "1")
    width = _length(raw_width)
    if width is None or not sheet.stroke_width.min <= width * scale <= sheet.stroke_width.max:
        measured = f" (scaled to {width * scale:g})" if width is not None and scale != 1 else ""
        expected = f"{sheet.stroke_width.min:g}–{sheet.stroke_width.max:g}"
        yield f"{label} stroke-width {_excerpt(raw_width)}{measured} must be {expected}"


def check_fragment(fragment: str, sheet: CharacterSheet) -> CharacterReport:
    """Check sanitized scene markup. Unsafe fragments raise UnsafeSvgError."""
    root = parse_fragment(fragment, kit=_doodle_kit()[1])
    local_ids = {node.attrib["id"]: node for node in root.iter() if "id" in node.attrib}
    styles = {node: _style(node) for node in root.iter()}
    scales = {node: _scaled_by(style["transform"]) for node, style in styles.items() if "transform" in style}
    allowed = {"head": sheet.heads, "body": sheet.bodies, "prop": sheet.props}
    violations: list[str] = []

    def head_at_origin(node: Element) -> bool:
        while node.tag == "use" and "href" in node.attrib:
            if styles[node].get("transform") or any(_length(node.get(axis, "0")) != 0 for axis in ("x", "y")):
                return False
            target = node.attrib["href"][1:]
            if target not in local_ids:
                return target.startswith("head-")
            node = local_ids[target]
        return False

    def walk(node: Element, inherited: dict[str, str], parent_scale: float | None) -> None:
        style = styles[node]
        paint = _paint(inherited, style)
        scale = scales.get(node, 1.0)
        scale = scale * parent_scale if scale is not None and parent_scale is not None else None
        if node.tag == "use" and "href" in node.attrib:
            target = node.attrib["href"][1:]
            if target in local_ids:
                walk(local_ids[target], paint, scale)
            else:
                kind = target.partition("-")[0]
                ids = allowed.get(kind)
                if ids is not None and target not in ids:
                    violations.append(f"{target} is not allowed by the sheet")
                if kind in {"head", "body"}:
                    violations.extend(_stroke_violations(target, paint, sheet, kit=True))
        if node.tag == "circle":
            radius = _length(node.get("r", "").strip())
            if radius is not None and 60 <= radius <= 80 and _color(paint.get("fill", "")) == "#ffffff":
                violations.append("hand-drawn head imitation: white circle with radius 60–80")

        bust = None
        for child in node:
            if child.tag == "path":
                if _bust_path(child, styles[child]):
                    bust = child
            else:
                if bust is not None and head_at_origin(child):
                    bust_style = styles[bust]
                    bust_paint = _paint(paint, bust_style)
                    fill = bust_paint.get("fill", "black")
                    if _color(fill) not in sheet.shirt_fills:
                        violations.append(f"close-up shirt fill {_excerpt(fill)} is not an allowed shirt colour")
                    bust_scale = scale if bust_style.get("vector-effect") != "non-scaling-stroke" else None
                    violations.extend(
                        _stroke_violations(
                            "close-up shirt",
                            bust_paint,
                            sheet,
                            kit=False,
                            scale=1.0 if bust_scale is None else bust_scale,
                        )
                    )
                bust = None
            walk(child, paint, scale)

    walk(root, {}, 1.0)
    return CharacterReport(tuple(violations))


def lock_episode(fragments: Mapping[str, str], sheet: CharacterSheet) -> EpisodeLockReport:
    """Check every scene against the same sheet and keep each scene's findings."""
    scenes = {}
    for scene_id, fragment in fragments.items():
        try:
            scenes[scene_id] = check_fragment(fragment, sheet)
        except UnsafeSvgError as exc:
            scenes[scene_id] = CharacterReport((f"unsafe SVG: {exc}",))
    return EpisodeLockReport(scenes)


class SameCharacterScorer(Protocol):
    """Score scene frames against the episode reference frame, keyed by scene ID."""

    # TODO(VS-15-007): Calibrate the scores on reference frames and use them in the scorecard.
    def score(self, reference_frame: Path, scene_frames: Mapping[str, Path]) -> Mapping[str, float] | None:
        """Return per-scene scores, or None when vision scoring was skipped."""
        ...


class OfflineSameCharacterScorer:
    """Skip vision scoring in an offline run."""

    def score(self, reference_frame: Path, scene_frames: Mapping[str, Path]) -> None:
        return None
