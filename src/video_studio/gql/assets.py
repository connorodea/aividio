"""Assets slice: list and delete a tenant's B-roll clips, and inspect B-roll layouts and job manifests.

Upload stays REST-only: it streams raw video bytes as the request body.
"""

import uuid

import strawberry

from video_studio import asset_api, broll_api
from video_studio.gql.context import Info, from_rest, rest


@strawberry.type
class Asset:
    name: str
    size_bytes: int
    tags: list[str]
    license: str | None
    author: str | None

    @classmethod
    def of(cls, out: asset_api.AssetOut) -> "Asset":
        return from_rest(cls, out)


@strawberry.type
class BrollLayout:
    id: str
    aliases: list[str]
    description: str

    @classmethod
    def of(cls, out: broll_api.BrollLayoutOut) -> "BrollLayout":
        return from_rest(cls, out)


@strawberry.type
class BrollProvenance:
    source: str
    license: str
    author: str | None
    url: str | None
    upload_id: str | None

    @classmethod
    def of(cls, out: broll_api.BrollProvenanceOut) -> "BrollProvenance":
        return from_rest(cls, out)


@strawberry.type
class BrollInsertRecord:
    index: int
    start_ms: int
    end_ms: int
    duration_ms: int
    query: str
    layout: str
    requested_layout: str
    source_mode: str
    asset_id: str
    path: str
    container: str | None
    sha256: str
    provenance: BrollProvenance

    @classmethod
    def of(cls, out: broll_api.BrollInsertRecordOut) -> "BrollInsertRecord":
        return from_rest(cls, out, provenance=BrollProvenance.of(out.provenance))


@strawberry.type
class BrollManifest:
    job_id: uuid.UUID
    source_upload_id: uuid.UUID | None
    frequency: int
    duration_ms: int
    insert_count: int
    inserts: list[BrollInsertRecord]

    @classmethod
    def of(cls, out: broll_api.BrollManifestOut) -> "BrollManifest":
        return from_rest(cls, out, inserts=[BrollInsertRecord.of(i) for i in out.inserts])


@strawberry.type
class AssetQuery:
    @strawberry.field
    def assets(self, info: Info) -> list[Asset]:
        return [Asset.of(o) for o in rest(asset_api.list_assets, info.context.tenant_id)]

    @strawberry.field(description="Supported B-roll layouts and user-facing aliases.")
    def broll_layouts(self, info: Info) -> list[BrollLayout]:
        return [BrollLayout.of(o) for o in rest(broll_api.list_broll_layouts, info.context.tenant_id)]

    @strawberry.field(description="Inserted B-roll assets, layouts, hashes, and provenance for a finished job.")
    def broll_manifest(self, info: Info, job_id: uuid.UUID) -> BrollManifest:
        return BrollManifest.of(rest(broll_api.get_broll_manifest, job_id, info.context.tenant_id, info.context.db))


@strawberry.type
class AssetMutation:
    @strawberry.mutation(description="Delete a clip by name; returns the deleted name.")
    def delete_asset(self, info: Info, name: str) -> str:
        return rest(asset_api.delete_asset, name, info.context.tenant_id)["deleted"]


QUERY = AssetQuery
MUTATION = AssetMutation
