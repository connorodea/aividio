"""POST/GET /v1/graphql: the GraphQL endpoint, authenticated and rate-limited like REST."""

from strawberry.fastapi import GraphQLRouter

from video_studio.api import DbSession, TenantId
from video_studio.gql.context import GqlContext
from video_studio.gql.schema import build_schema


def _context(tenant_id: TenantId, db: DbSession) -> GqlContext:
    return GqlContext(tenant_id, db)


schema = build_schema()
router = GraphQLRouter(schema, path="/v1/graphql", context_getter=_context)
