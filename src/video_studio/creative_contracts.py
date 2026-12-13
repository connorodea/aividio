"""Creative request and catalog models shared by Studio's HTTP and MCP interfaces."""

from __future__ import annotations

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, StringConstraints, field_validator, model_validator

from video_studio.graphics.creative_design import (
    MAX_DESIGN_IMAGE_OPTIONS,
    MAX_VARIABLES,
    CreativeDesign,
    DesignReference,
    DesignValues,
    ImageVariable,
)
from video_studio.graphics.creative_spec import AssetId, Identifier, image_refs
from video_studio.graphics.motion_audio import MAX_AUDIO_TRACKS, AudioCue, Frame

MAX_REVISIONS_PER_TENANT = 128
Revision = Annotated[int, Field(ge=1, le=2_147_483_647)]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


def _design_assets(design: CreativeDesign) -> dict[str, str]:
    return image_refs(design.composition) | {
        image.asset_id: image.asset_sha256
        for variable in design.variables
        if isinstance(variable, ImageVariable)
        for image in variable.options
    }


class ElementManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    format_version: Literal[1] = 1
    library_id: Identifier
    reference: DesignReference
    title: Label
    license: Label
    source_url: HttpUrl | None = None
    design: CreativeDesign
    asset_bindings: dict[AssetId, UUID] = Field(default_factory=dict, max_length=MAX_DESIGN_IMAGE_OPTIONS)

    @model_validator(mode="after")
    def check_pins(self) -> ElementManifest:
        if self.reference != self.design.reference:
            raise ValueError("design reference does not match design content")
        if self.asset_bindings.keys() != _design_assets(self.design).keys():
            raise ValueError("asset bindings must match every image in the design")
        if self.source_url and (self.source_url.username or self.source_url.password):
            raise ValueError("source URL cannot include credentials")
        return self


class ElementCatalogEntry(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    library_id: Identifier
    reference: DesignReference
    title: Label
    license: Label
    variables: dict[str, str]


class ElementSummary(ElementCatalogEntry):
    source_url: HttpUrl | None


def summarize_element(element: ElementManifest) -> ElementSummary:
    return ElementSummary(
        library_id=element.library_id,
        reference=element.reference,
        title=element.title,
        license=element.license,
        source_url=element.source_url,
        variables={variable.name: variable.kind for variable in element.design.variables},
    )


RenderFormat = Literal["png", "jpeg", "mp4"]


class RenderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    library_id: Identifier
    reference: DesignReference
    values: DesignValues = Field(default_factory=DesignValues)
    format: RenderFormat
    frame: Frame | None = None
    transparent: Annotated[bool, Field(strict=True)] = False
    audio: tuple[AudioCue, ...] = Field(default=(), max_length=MAX_AUDIO_TRACKS)
    chunk_frames: Annotated[int, Field(strict=True, ge=1, le=7200)] | None = None
    concurrency: Annotated[int, Field(strict=True, ge=1, le=16)] | None = None

    @model_validator(mode="after")
    def _check_options(self) -> RenderRequest:
        if self.format == "mp4" and self.frame is not None:
            raise ValueError("video renders use the complete composition")
        if self.transparent and self.format != "png":
            raise ValueError("only PNG supports transparency")
        if self.audio and self.format != "mp4":
            raise ValueError("only MP4 supports audio cues")
        if (self.chunk_frames is not None or self.concurrency is not None) and self.format != "mp4":
            raise ValueError("chunk_frames and concurrency only apply to MP4 renders")
        return self


class BatchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    render: RenderRequest
    data_format: Literal["csv", "json"]
    data: str = Field(min_length=1)
    bindings: tuple[Annotated[str, Field(min_length=1, max_length=256)], ...] = Field(
        default=(), max_length=MAX_VARIABLES
    )

    @field_validator("name")
    @classmethod
    def name_has_text(cls, name: str) -> str:
        if not name.strip():
            raise ValueError("name must not be blank")
        return name
