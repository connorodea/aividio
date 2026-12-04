"""Publish and resolve immutable design revisions using workspace media."""

from __future__ import annotations

from collections.abc import Collection
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, StringConstraints, model_validator
from sqlalchemy import func, select

from video_studio.api import DbSession, TenantId
from video_studio.db import CreativeElementRevision, Tenant
from video_studio.graphics.creative_design import (
    MAX_DESIGN_IMAGE_OPTIONS,
    MAX_VALUES_BYTES,
    CreativeDesign,
    DesignReference,
    DesignValues,
    ImageVariable,
    bind_design,
    parse_json_object,
)
from video_studio.graphics.creative_spec import (
    MAX_SPEC_BYTES,
    MAX_TOTAL_IMAGE_SOURCE_BYTES,
    AssetId,
    CreativeSpec,
    Identifier,
    Sha256,
    image_refs,
)
from video_studio.media_library import MediaLibraryNotFoundError, _ensure_verified_local_source
from video_studio.raster_asset import MAX_IMAGE_SOURCE_BYTES
from video_studio.studio.drive_import import library

router = APIRouter(prefix="/v1/creative/elements", tags=["creative elements"])
MAX_ELEMENT_BYTES = MAX_SPEC_BYTES + 32 * 1024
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


class ResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sha256: Sha256
    values: DesignValues = Field(default_factory=DesignValues)


class ResolvedElement(BaseModel):
    reference: DesignReference
    composition: CreativeSpec
    text: dict[str, str]
    assets: dict[str, UUID]


async def _read_json(request: Request, limit: int) -> dict:
    payload = bytearray()
    async for chunk in request.stream():
        if len(payload) + len(chunk) > limit:
            raise HTTPException(413, "creative element request is too large")
        payload.extend(chunk)
    try:
        return parse_json_object(bytes(payload), limit)
    except ValueError:
        raise HTTPException(422, "invalid creative element JSON") from None


async def _read_manifest(request: Request, _tenant: TenantId) -> ElementManifest:
    data = await _read_json(request, MAX_ELEMENT_BYTES)
    try:
        return ElementManifest.model_validate(data)
    except ValueError:
        raise HTTPException(422, "invalid creative element manifest") from None


async def _read_values(request: Request, _tenant: TenantId) -> ResolveRequest:
    data = await _read_json(request, MAX_VALUES_BYTES)
    try:
        return ResolveRequest.model_validate(data)
    except ValueError:
        raise HTTPException(422, "invalid creative element values") from None


def _verify_assets(
    tenant_id: UUID, bindings: dict[str, UUID], pins: dict[str, str], selected: Collection[str]
) -> dict[str, Path]:
    if not pins:
        return {}
    paths = {}
    media = library()
    total_bytes = 0
    try:
        for asset_id, sha256 in pins.items():
            item = media.get(tenant_id, bindings[asset_id])
            if item.category not in ("image", "logo") or item.sha256 != sha256:
                raise HTTPException(422, "creative image does not match its pinned type or digest")
            if not 0 < item.size_bytes <= MAX_IMAGE_SOURCE_BYTES:
                raise HTTPException(422, "creative image exceeds its source size limit")
            if asset_id in selected:
                total_bytes += item.size_bytes
                if total_bytes > MAX_TOTAL_IMAGE_SOURCE_BYTES:
                    raise HTTPException(422, "creative images exceed the composition size limit")
            paths[asset_id] = _ensure_verified_local_source(media.storage_root, item, object_store=media.object_store)
    except MediaLibraryNotFoundError:
        raise HTTPException(404, "creative image not found") from None
    return paths


def _get_revision(db: DbSession, tenant_id: UUID, library_id: str, design_id: str, revision: int) -> ElementManifest:
    entry = db.get(CreativeElementRevision, (tenant_id, library_id, design_id, revision))
    if entry is None:
        raise HTTPException(404, "creative element revision not found")
    return ElementManifest.model_validate(entry.manifest)


def _replay(existing: CreativeElementRevision, content: dict, response: Response) -> ElementManifest:
    if existing.manifest != content:
        raise HTTPException(409, "creative element revision is already published")
    response.status_code = 200
    return ElementManifest.model_validate(existing.manifest)


@router.post(
    "",
    status_code=201,
    response_model=ElementManifest,
    responses={200: {"model": ElementManifest}},
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ElementManifest"}}},
        },
    },
)
def save_element(
    response: Response,
    tenant_id: TenantId,
    db: DbSession,
    manifest: Annotated[ElementManifest, Depends(_read_manifest)],
) -> ElementManifest:
    ref = manifest.reference
    key = (tenant_id, manifest.library_id, ref.design_id, ref.revision)
    content = manifest.model_dump(mode="json")
    if existing := db.get(CreativeElementRevision, key):
        return _replay(existing, content, response)

    composition, _ = bind_design(manifest.design, ref)
    _verify_assets(tenant_id, manifest.asset_bindings, _design_assets(manifest.design), image_refs(composition))

    # Lock before lookup and quota evaluation so concurrent saves see the committed winner.
    if db.scalar(select(Tenant.id).where(Tenant.id == tenant_id).with_for_update()) is None:
        raise HTTPException(404, "tenant not found")
    if existing := db.get(CreativeElementRevision, key):
        return _replay(existing, content, response)
    count = db.scalar(
        select(func.count()).select_from(CreativeElementRevision).where(CreativeElementRevision.tenant_id == tenant_id)
    )
    if count >= MAX_REVISIONS_PER_TENANT:
        raise HTTPException(409, "creative element revision limit reached")
    db.add(
        CreativeElementRevision(
            tenant_id=tenant_id,
            library_id=manifest.library_id,
            design_id=ref.design_id,
            revision=ref.revision,
            manifest=content,
        )
    )
    db.commit()
    return manifest


@router.get("")
def list_elements(
    tenant_id: TenantId,
    db: DbSession,
    library_id: Identifier | None = None,
    offset: Annotated[int, Query(ge=0, le=MAX_REVISIONS_PER_TENANT)] = 0,
    limit: Annotated[int, Query(ge=1, le=50)] = 25,
) -> list[ElementSummary]:
    rows = select(CreativeElementRevision).where(CreativeElementRevision.tenant_id == tenant_id)
    if library_id is not None:
        rows = rows.where(CreativeElementRevision.library_id == library_id)
    rows = rows.order_by(
        CreativeElementRevision.library_id, CreativeElementRevision.design_id, CreativeElementRevision.revision
    )
    return [
        summarize_element(ElementManifest.model_validate(entry.manifest))
        for entry in db.scalars(rows.offset(offset).limit(limit))
    ]


@router.get("/{library_id}/{design_id}/{revision}")
def export_element(
    library_id: Identifier, design_id: Identifier, revision: Revision, tenant_id: TenantId, db: DbSession
) -> ElementManifest:
    return _get_revision(db, tenant_id, library_id, design_id, revision)


@router.post(
    "/{library_id}/{design_id}/{revision}/resolve",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["sha256"],
                        "properties": {
                            "sha256": {"type": "string", "minLength": 64, "maxLength": 64},
                            "values": {"type": "object", "description": "Optional native DesignValues overrides."},
                        },
                    },
                }
            },
        }
    },
)
def resolve_element(
    library_id: Identifier,
    design_id: Identifier,
    revision: Revision,
    tenant_id: TenantId,
    db: DbSession,
    request: Annotated[ResolveRequest, Depends(_read_values)],
) -> ResolvedElement:
    element = _get_revision(db, tenant_id, library_id, design_id, revision)
    resolved = bind_element(element, request)
    pins = image_refs(resolved.composition)
    _verify_assets(tenant_id, resolved.assets, pins, pins)
    return resolved


def bind_element(element: ElementManifest, request: ResolveRequest) -> ResolvedElement:
    if request.sha256 != element.reference.sha256:
        raise HTTPException(409, "creative element digest does not match this revision")
    try:
        composition, text = bind_design(element.design, element.reference, request.values)
    except ValueError:
        raise HTTPException(422, "creative element values do not match the design") from None
    pins = image_refs(composition)
    assets = {asset_id: element.asset_bindings[asset_id] for asset_id in pins}
    return ResolvedElement(reference=element.reference, composition=composition, text=text, assets=assets)
