"""Immutable authoring designs and typed variants over the existing creative compiler.

This is not a design database, tenant authorization boundary, or second renderer.
The job adapter must authorize the stored design/version and image bytes first.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from video_studio.graphics.creative_spec import (
    MAX_LAYERS,
    MAX_SPEC_BYTES,
    MAX_TEXT,
    AssetId,
    Color,
    CreativeSpec,
    FontId,
    Identifier,
    RasterLayer,
    Sha256,
    Text,
    TextLayer,
    compile_scene,
)
from video_studio.graphics.scene import MAX_HEIGHT, MAX_WIDTH, SceneSpec

MAX_VARIABLES = 64
MAX_VALUES_BYTES = 64 * 1024
MAX_DATA_BYTES = 1024 * 1024
MAX_RENDER_REQUEST_BYTES = MAX_VALUES_BYTES + 8 * 1024
MAX_BATCH_BYTES = 2 * MAX_DATA_BYTES + MAX_RENDER_REQUEST_BYTES
MAX_DESIGN_IMAGE_OPTIONS = 32


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class DesignReference(_Model):
    design_id: Identifier
    revision: int = Field(strict=True, ge=1, le=2_147_483_647)
    sha256: Sha256


class ImageReference(_Model):
    asset_id: AssetId
    asset_sha256: Sha256


class Length(_Model):
    """Pixels, or a fraction of the bound canvas axis; never a CSS expression."""

    value: float = Field(strict=True, ge=-8192, le=8192)
    unit: Literal["px", "fraction"] = "px"

    @model_validator(mode="after")
    def _fraction_bounds(self) -> Length:
        if self.unit == "fraction" and abs(self.value) > 2:
            raise ValueError("fraction lengths must be in [-2, 2]")
        return self

    def pixels(self, axis: int) -> int:
        return round(self.value * axis if self.unit == "fraction" else self.value)


class Layout(_Model):
    """Size and base translation, added to existing animation keyframes."""

    width: Length
    height: Length
    x: Length = Length(value=0)
    y: Length = Length(value=0)
    fit: Literal["contain", "cover", "fill"] | None = None


LayerIds = Annotated[tuple[Identifier, ...], Field(min_length=1, max_length=MAX_LAYERS)]


class TextVariable(_Model):
    kind: Literal["text"]
    name: Identifier
    default: Text
    max_length: int = Field(default=MAX_TEXT, strict=True, ge=1, le=MAX_TEXT)


class ColorVariable(_Model):
    kind: Literal["color"]
    name: Identifier
    default: Color
    layer_ids: tuple[Identifier, ...] = Field(default=(), max_length=MAX_LAYERS)
    background: bool = Field(default=False, strict=True)


class ImageVariable(_Model):
    kind: Literal["image"]
    name: Identifier
    layer_ids: LayerIds
    default: ImageReference
    options: tuple[ImageReference, ...] = Field(min_length=1, max_length=8)


class GeometryVariable(_Model):
    kind: Literal["geometry"]
    name: Identifier
    layer_id: Identifier
    default: Layout


class FontVariable(_Model):
    kind: Literal["font"]
    name: Identifier
    layer_ids: LayerIds
    default: FontId
    options: tuple[FontId, ...] = Field(min_length=1, max_length=2)


Variable = Annotated[
    TextVariable | ColorVariable | ImageVariable | GeometryVariable | FontVariable, Field(discriminator="kind")
]


class TextValue(_Model):
    kind: Literal["text"]
    name: Identifier
    value: Text


class ColorValue(_Model):
    kind: Literal["color"]
    name: Identifier
    value: Color


class ImageValue(_Model):
    kind: Literal["image"]
    name: Identifier
    value: ImageReference


class GeometryValue(_Model):
    kind: Literal["geometry"]
    name: Identifier
    value: Layout


class FontValue(_Model):
    kind: Literal["font"]
    name: Identifier
    value: FontId


Value = Annotated[TextValue | ColorValue | ImageValue | GeometryValue | FontValue, Field(discriminator="kind")]


class Canvas(_Model):
    width: int = Field(strict=True, ge=2, le=MAX_WIDTH)
    height: int = Field(strict=True, ge=2, le=MAX_HEIGHT)

    @model_validator(mode="after")
    def _even(self) -> Canvas:
        if self.width % 2 or self.height % 2:
            raise ValueError("canvas dimensions must be even")
        return self


class DesignValues(_Model):
    canvas: Canvas | None = None
    overrides: tuple[Value, ...] = Field(default=(), max_length=MAX_VARIABLES)

    @model_validator(mode="after")
    def _bounded(self) -> DesignValues:
        if len({v.name for v in self.overrides}) != len(self.overrides):
            raise ValueError("duplicate variable override")
        if len(self.model_dump_json().encode()) > MAX_VALUES_BYTES:
            raise ValueError("design overrides exceed encoded size budget")
        return self


class CreativeDesign(_Model):
    schema_version: Literal["1"] = "1"
    design_id: Identifier
    revision: int = Field(strict=True, ge=1, le=2_147_483_647)
    composition: CreativeSpec
    variables: tuple[Variable, ...] = Field(default=(), max_length=MAX_VARIABLES)

    @property
    def reference(self) -> DesignReference:
        canonical = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), allow_nan=False)
        return DesignReference(
            design_id=self.design_id, revision=self.revision, sha256=hashlib.sha256(canonical.encode()).hexdigest()
        )

    @model_validator(mode="after")
    def _contract(self) -> CreativeDesign:
        if len(self.model_dump_json().encode()) > MAX_SPEC_BYTES:
            raise ValueError("design exceeds encoded size budget")
        if len({v.name for v in self.variables}) != len(self.variables):
            raise ValueError("duplicate design variable")
        text_names = {
            layer.variable for layer in self.composition.layers if isinstance(layer, TextLayer) and layer.variable
        }
        if text_names != {v.name for v in self.variables if isinstance(v, TextVariable)}:
            raise ValueError("text variables must match composition slots exactly")
        layers = {layer.id: layer for layer in self.composition.layers}
        targets: set[tuple[str, str]] = set()
        refs = {
            layer.asset_id: layer.asset_sha256 for layer in self.composition.layers if isinstance(layer, RasterLayer)
        }
        for variable in self.variables:
            if isinstance(variable, TextVariable):
                if len(variable.default) > variable.max_length:
                    raise ValueError("default text exceeds variable limit")
                continue
            ids = (variable.layer_id,) if isinstance(variable, GeometryVariable) else variable.layer_ids
            if isinstance(variable, ColorVariable) and variable.background:
                key = ("color", "@background")
                if key in targets:
                    raise ValueError("overlapping variable targets")
                targets.add(key)
            if not ids and not (isinstance(variable, ColorVariable) and variable.background):
                raise ValueError("variable has no target")
            if len(set(ids)) != len(ids):
                raise ValueError("duplicate variable layer target")
            for layer_id in ids:
                layer = layers.get(layer_id)
                if layer is None:
                    raise ValueError("unknown variable layer target")
                if isinstance(variable, ColorVariable) and layer.kind not in ("text", "rectangle"):
                    raise ValueError("color variable requires a text or rectangle target")
                if isinstance(variable, ImageVariable) and not isinstance(layer, RasterLayer):
                    raise ValueError("image variable requires an image target")
                if isinstance(variable, FontVariable) and not isinstance(layer, TextLayer):
                    raise ValueError("font variable requires a text target")
                key = (variable.kind, layer_id)
                if key in targets:
                    raise ValueError("overlapping variable targets")
                targets.add(key)
            if isinstance(variable, (ImageVariable, FontVariable)):
                if variable.default not in variable.options or len(set(variable.options)) != len(variable.options):
                    raise ValueError("default must be in unique variable options")
            if isinstance(variable, ImageVariable):
                for image in variable.options:
                    if refs.setdefault(image.asset_id, image.asset_sha256) != image.asset_sha256:
                        raise ValueError("conflicting design image digests")
        if len(refs) > MAX_DESIGN_IMAGE_OPTIONS:
            raise ValueError("too many design image options")
        _bind(self, DesignValues())  # Reject invalid defaults before storing/queueing a design.
        return self


def _bind(design: CreativeDesign, values: DesignValues) -> tuple[CreativeSpec, dict[str, str]]:
    overrides = {value.name: value for value in values.overrides}
    variables = {variable.name: variable for variable in design.variables}
    if set(overrides) - set(variables):
        raise ValueError("unknown design variable override")
    data = design.composition.model_dump(mode="json")
    if values.canvas is not None:
        data.update(values.canvas.model_dump())
    layers = {layer["id"]: layer for layer in data["layers"]}
    text = {}
    for name, variable in variables.items():
        override = overrides.get(name)
        if override is not None and override.kind != variable.kind:
            raise ValueError("variable override kind mismatch")
        value = variable.default if override is None else override.value
        if isinstance(variable, TextVariable):
            if len(value) > variable.max_length:
                raise ValueError("text override exceeds variable limit")
            text[name] = value
        elif isinstance(variable, ColorVariable):
            if variable.background:
                data["background"] = value
            for layer_id in variable.layer_ids:
                layers[layer_id]["color"] = value
        elif isinstance(variable, ImageVariable):
            if value not in variable.options:
                raise ValueError("image override is not an approved design option")
            for layer_id in variable.layer_ids:
                layers[layer_id].update(value.model_dump())
        elif isinstance(variable, FontVariable):
            if value not in variable.options:
                raise ValueError("font override is not an approved design option")
            for layer_id in variable.layer_ids:
                layers[layer_id]["font_id"] = value
        else:
            layer = layers[variable.layer_id]
            layer["width"] = value.width.pixels(data["width"])
            layer["height"] = value.height.pixels(data["height"])
            dx, dy = value.x.pixels(data["width"]), value.y.pixels(data["height"])
            for keyframe in layer["keyframes"]:
                keyframe["x"] += dx
                keyframe["y"] += dy
            if value.fit is not None:
                if layer["kind"] != "image":
                    raise ValueError("image fit requires an image target")
                layer["fit"] = value.fit
    # Revalidate every resolved bound, asset count/digest, finite transform and pixel-frame budget.
    return CreativeSpec.model_validate(data), text


def bind_design(
    design: CreativeDesign, reference: DesignReference, values: DesignValues | None = None
) -> tuple[CreativeSpec, dict[str, str]]:
    """Resolve exactly one immutable revision; never silently select a newer design."""
    if not isinstance(design, CreativeDesign) or not isinstance(reference, DesignReference):
        raise ValueError("validated design and reference required")
    if design.reference != reference:
        raise ValueError("design reference does not match content/revision")
    if values is not None and not isinstance(values, DesignValues):
        raise ValueError("validated design values required")
    return _bind(design, DesignValues() if values is None else values)


def compile_design(
    design: CreativeDesign,
    reference: DesignReference,
    values: DesignValues | None = None,
    *,
    still_frame: int | None = None,
    frame_ranges: tuple[tuple[int, int], ...] | None = None,
    resolved_images: Mapping[str, bytes] | None = None,
    transparent: bool = False,
) -> SceneSpec:
    """Use existing SceneSpec capture; supplied bytes still need tenant authorization."""
    composition, text = bind_design(design, reference, values)
    return compile_scene(
        composition,
        text,
        still_frame=still_frame,
        frame_ranges=frame_ranges,
        resolved_images=resolved_images,
        transparent=transparent,
    )


def parse_json_data(payload: str | bytes, limit: int, *, preserve_number_text: bool = False) -> object:
    """Decode bounded JSON and reject ambiguous duplicate keys and nonfinite constants."""
    if type(payload) not in (str, bytes) or len(payload.encode() if isinstance(payload, str) else payload) > limit:
        raise ValueError("serialized design input exceeds budget or has invalid type")

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    def constant(_):
        raise ValueError("nonfinite JSON value")

    try:
        return json.loads(
            payload,
            object_pairs_hook=unique,
            parse_constant=constant,
            parse_int=str if preserve_number_text else int,
            parse_float=str if preserve_number_text else float,
        )
    except (UnicodeError, RecursionError) as exc:
        raise ValueError("invalid serialized design input") from exc


def parse_json_object(payload: str | bytes, limit: int) -> dict:
    data = parse_json_data(payload, limit)
    if not isinstance(data, dict):
        raise ValueError("design input must be a JSON object")
    return data


def parse_design(payload: str | bytes) -> CreativeDesign:
    """Required JSON admission path: reject duplicate keys before a dict loses them."""
    return CreativeDesign.model_validate(parse_json_object(payload, MAX_SPEC_BYTES))


def parse_values(payload: str | bytes) -> DesignValues:
    return DesignValues.model_validate(parse_json_object(payload, MAX_VALUES_BYTES))
