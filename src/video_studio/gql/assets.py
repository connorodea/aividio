"""Assets slice: list and delete a tenant's B-roll clips through the REST handlers.

Upload stays REST-only: it streams raw video bytes as the request body.
"""

import strawberry

from video_studio import asset_api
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
class AssetQuery:
    @strawberry.field
    def assets(self, info: Info) -> list[Asset]:
        return [Asset.of(o) for o in rest(asset_api.list_assets, info.context.tenant_id)]


@strawberry.type
class AssetMutation:
    @strawberry.mutation(description="Delete a clip by name; returns the deleted name.")
    def delete_asset(self, info: Info, name: str) -> str:
        return rest(asset_api.delete_asset, name, info.context.tenant_id)["deleted"]


QUERY = AssetQuery
MUTATION = AssetMutation
