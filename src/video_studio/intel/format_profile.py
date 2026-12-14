"""A validated, immutable description of a reference video's reusable format."""

import json
from collections.abc import Mapping
from typing import Annotated, Any, Literal

from pydantic import ConfigDict, Field, StringConstraints, TypeAdapter, model_validator
from pydantic.dataclasses import dataclass

_CONFIG = ConfigDict(extra="forbid", strict=True)
Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=180)]
Color = Annotated[str, StringConstraints(pattern=r"^#[0-9a-fA-F]{6}$")]


@dataclass(frozen=True, config=_CONFIG)
class SectionBeat:
    beat: Note
    runtime_pct: Annotated[float, Field(gt=0, le=100)]


@dataclass(frozen=True, config=_CONFIG)
class VisualRecipe:
    palette_hexes: Annotated[tuple[Color, ...], Field(max_length=6)]
    character_description: Note | None
    scene_types: Annotated[tuple[Note, ...], Field(max_length=6)]
    on_screen_text_density: Literal["none", "low", "medium", "high"] | None


@dataclass(frozen=True, config=_CONFIG)
class FormatProfile:
    hook_pattern: Note
    section_beats: Annotated[tuple[SectionBeat, ...], Field(min_length=1, max_length=8)]
    retention_devices: Annotated[tuple[Note, ...], Field(max_length=6)]
    tone_voice_notes: Note
    cta: Note | None
    wpm_target: Annotated[float, Field(gt=0, le=500)] | None
    visual_recipe: VisualRecipe

    @model_validator(mode="after")
    def _runtime_percentages(self) -> "FormatProfile":
        if not 95 <= sum(beat.runtime_pct for beat in self.section_beats) <= 105:
            raise ValueError("section beats must cover approximately 100% of runtime")
        return self

    def to_dict(self) -> dict[str, Any]:
        return FORMAT_SCHEMA.dump_python(self, mode="json")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "FormatProfile":
        return FORMAT_SCHEMA.validate_json(json.dumps(dict(data), allow_nan=False))


FORMAT_SCHEMA = TypeAdapter(FormatProfile)
