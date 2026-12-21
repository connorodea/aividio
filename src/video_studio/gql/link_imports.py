"""Link imports slice: rights-attested YouTube & social video imports via REST handlers (VS-09-007)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

import strawberry
from strawberry.scalars import JSON

from video_studio import link_import_api
from video_studio.caption_pipeline import CaptionOptions
from video_studio.gql.context import Info, body, from_rest, rest


@strawberry.type
class LinkImportCaptionJob:
    id: uuid.UUID
    topic: str
    template: str
    status: str
    progress: float
    source_upload_id: uuid.UUID | None
    created_at: datetime

    @classmethod
    def of(cls, out: Any) -> LinkImportCaptionJob:
        return from_rest(cls, out, status=str(out.status.value if hasattr(out.status, "value") else out.status))


@strawberry.type
class LinkImportLimits:
    plan: str
    max_video_bytes: int
    max_video_seconds: int

    @classmethod
    def of(cls, out: link_import_api.LinkImportLimitsOut) -> LinkImportLimits:
        return from_rest(cls, out)


@strawberry.type
class LinkImportPlatform:
    id: str
    label: str
    hosts: list[str]
    downloader: str
    requires_rights_attestation: bool
    drm_circumvention_allowed: bool
    notes: str

    @classmethod
    def of(cls, out: Any) -> LinkImportPlatform:
        return from_rest(cls, out, hosts=list(out.hosts))


@strawberry.type
class LinkImportPlatforms:
    platforms: list[LinkImportPlatform]
    license_bases: list[str]
    rights_attestation_required: bool
    drm_circumvention_allowed: bool
    ssrf_guard_enabled: bool
    limits: LinkImportLimits

    @classmethod
    def of(cls, out: link_import_api.LinkImportPlatformsOut) -> LinkImportPlatforms:
        return from_rest(
            cls,
            out,
            platforms=[LinkImportPlatform.of(p) for p in out.platforms],
            license_bases=list(out.license_bases),
            limits=LinkImportLimits.of(out.limits),
        )


@strawberry.type
class LinkImportInspectResult:
    url: str
    platform: str
    downloader: str
    external_video_id: str | None
    ssrf_checked: bool
    rights_attestation_required: bool
    drm_circumvention_allowed: bool
    limits: LinkImportLimits

    @classmethod
    def of(cls, out: link_import_api.LinkImportInspectOut) -> LinkImportInspectResult:
        return from_rest(cls, out, limits=LinkImportLimits.of(out.limits))


@strawberry.type
class LinkImportRecord:
    id: uuid.UUID
    job_id: uuid.UUID | None
    upload_id: uuid.UUID | None
    project_id: uuid.UUID | None
    platform: str
    source_url: str
    external_video_id: str | None
    source_title: str | None
    source_author: str | None
    filename: str | None
    downloader: str
    rights_attested: bool
    rights_statement: str
    license_basis: str
    attested_by: str
    attested_at: datetime
    attribution: str | None
    provenance: JSON
    status: str
    error: str | None
    size_bytes: int | None
    duration_ms: int | None
    width: int | None
    height: int | None
    sha256: str | None
    created_at: datetime
    completed_at: datetime | None

    @classmethod
    def of(cls, out: link_import_api.LinkImportOut) -> LinkImportRecord:
        return from_rest(cls, out)


@strawberry.type
class LinkImportProvenance:
    link_import_id: uuid.UUID
    upload_id: uuid.UUID | None
    platform: str
    source_url: str
    external_video_id: str | None
    source_title: str | None
    source_author: str | None
    downloader: str
    drm_checked: bool
    rights_attested: bool
    rights_statement: str
    license_basis: str
    attested_by: str
    attested_at: datetime
    attribution: str | None
    sha256: str | None
    size_bytes: int | None
    duration_ms: int | None
    provenance: JSON

    @classmethod
    def of(cls, out: link_import_api.LinkImportProvenanceOut) -> LinkImportProvenance:
        return from_rest(cls, out)


@strawberry.type
class LinkImportQuery:
    @strawberry.field
    def link_import_platforms(self, info: Info) -> LinkImportPlatforms:
        return LinkImportPlatforms.of(
            rest(link_import_api.list_link_import_platforms, info.context.tenant_id, info.context.db)
        )

    @strawberry.field
    def link_imports(
        self,
        info: Info,
        status: str | None = None,
        platform: str | None = None,
        limit: int = 50,
    ) -> list[LinkImportRecord]:
        rows = rest(
            link_import_api.list_link_imports,
            info.context.tenant_id,
            info.context.db,
            status_filter=status,
            platform=platform,
            limit=limit,
        )
        return [LinkImportRecord.of(r) for r in rows]

    @strawberry.field
    def link_import(self, info: Info, id: uuid.UUID) -> LinkImportRecord:
        return LinkImportRecord.of(rest(link_import_api.get_link_import, id, info.context.tenant_id, info.context.db))

    @strawberry.field
    def link_import_provenance(self, info: Info, id: uuid.UUID) -> LinkImportProvenance:
        return LinkImportProvenance.of(
            rest(link_import_api.get_link_import_provenance, id, info.context.tenant_id, info.context.db)
        )


@strawberry.type
class LinkImportMutation:
    @strawberry.mutation
    def inspect_link_import(self, info: Info, url: str) -> LinkImportInspectResult:
        req = body(link_import_api.LinkImportInspectRequest, url=url)
        return LinkImportInspectResult.of(
            rest(link_import_api.inspect_link_import, req, info.context.tenant_id, info.context.db)
        )

    @strawberry.mutation
    def create_link_import(
        self,
        info: Info,
        url: str,
        rights_attested: bool,
        rights_statement: str,
        attested_by: str,
        license_basis: str = "owner",
        attested_at: datetime | None = None,
        attribution: str | None = None,
        filename: str | None = None,
        create_project: bool = False,
        name: str | None = None,
        folder: str = "/",
        idempotency_key: str | None = None,
    ) -> LinkImportRecord:
        req = body(
            link_import_api.LinkImportCreateRequest,
            url=url,
            rights_attested=rights_attested,
            rights_statement=rights_statement,
            attested_by=attested_by,
            license_basis=license_basis,
            attested_at=attested_at,
            attribution=attribution,
            filename=filename,
            create_project=create_project,
            name=name,
            folder=folder,
        )
        return LinkImportRecord.of(
            rest(
                link_import_api.create_link_import,
                req,
                info.context.tenant_id,
                info.context.db,
                idempotency_key=idempotency_key,
            )
        )

    @strawberry.mutation
    def caption_link_import(
        self,
        info: Info,
        id: uuid.UUID,
        style: str | None = None,
        aspect: str | None = None,
        idempotency_key: str | None = None,
    ) -> LinkImportCaptionJob:
        cap_kwargs: dict[str, Any] = {}
        if style is not None:
            cap_kwargs["style"] = style
        if aspect is not None:
            cap_kwargs["aspect"] = aspect
        captions = body(CaptionOptions, **cap_kwargs) if cap_kwargs else None
        req = body(link_import_api.LinkImportCaptionRequest, captions=captions)
        return LinkImportCaptionJob.of(
            rest(
                link_import_api.caption_link_import,
                id,
                req,
                info.context.tenant_id,
                info.context.db,
                idempotency_key=idempotency_key,
            )
        )

    @strawberry.mutation
    def delete_link_import(self, info: Info, id: uuid.UUID) -> bool:
        rest(link_import_api.delete_link_import, id, info.context.tenant_id, info.context.db)
        return True


QUERY = LinkImportQuery
MUTATION = LinkImportMutation
