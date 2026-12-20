"""POST/GET /v1/graphql: the GraphQL endpoint, authenticated and rate-limited like REST."""

from fastapi import Request
from strawberry.fastapi import GraphQLRouter

from video_studio.api import DbSession, TenantId
from video_studio.gql.context import GqlContext
from video_studio.gql.schema import build_schema


def _context(tenant_id: TenantId, request: Request, db: DbSession) -> GqlContext:
    return GqlContext(
        tenant_id,
        db,
        role=str(getattr(request.state, "role", "owner")),
        user_id=getattr(request.state, "user_id", None),
        session_id=getattr(request.state, "session_id", None),
    )


schema = build_schema()
router = GraphQLRouter(schema, path="/v1/graphql", context_getter=_context)
