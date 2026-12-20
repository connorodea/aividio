"""The GraphQL schema: every slice module's QUERY and MUTATION merged into one."""

import importlib

import strawberry
from graphql import GraphQLError, OperationType
from strawberry.extensions import MaskErrors, MaxAliasesLimiter, QueryDepthLimiter, SchemaExtension
from strawberry.tools import merge_types

from video_studio.gql.context import ArgumentError

SLICES = (
    "jobs",
    "agent_runs",
    "assets",
    "channels",
    "usage",
    "visual_styles",
    "team",
    "research",
    "dialogues",
    "motion_graphics",
    "intel",
    "music_videos",
    "characters",
    "longform",
    "avatars",
    "voice_cloning",
    "self_avatars",
    "music",
    "link_imports",
    "storyboards",
    "retention_timeline",
)


class _ViewerMutationGuard(SchemaExtension):
    """Block GraphQL mutations for read-only viewer credentials."""

    def on_execute(self):
        ctx = self.execution_context.context
        if (
            self.execution_context.operation_type == OperationType.MUTATION
            and getattr(ctx, "role", "owner") == "viewer"
        ):
            raise GraphQLError("viewer role is read-only", extensions={"code": "FORBIDDEN", "status": 403})
        yield


def _modules():
    for name in SLICES:
        full = f"video_studio.gql.{name}"
        try:
            yield importlib.import_module(full)
        except ModuleNotFoundError as exc:
            if exc.name != full:
                raise


def _public(error: GraphQLError) -> bool:
    """GraphQL validation errors, translated REST/body errors, and our own argument checks keep their message."""
    original = error.original_error
    return original is None or "code" in (error.extensions or {}) or isinstance(original, ArgumentError)


class _Schema(strawberry.Schema):
    def process_errors(self, errors: list[GraphQLError], execution_context=None) -> None:
        unexpected = [e for e in errors if not _public(e)]
        if unexpected:
            super().process_errors(unexpected, execution_context)


def build_schema() -> strawberry.Schema:
    mods = list(_modules())
    queries = tuple(m.QUERY for m in mods if getattr(m, "QUERY", None))
    mutations = tuple(m.MUTATION for m in mods if getattr(m, "MUTATION", None))
    return _Schema(
        query=merge_types("Query", queries),
        mutation=merge_types("Mutation", mutations) if mutations else None,
        extensions=[
            lambda: QueryDepthLimiter(max_depth=8),
            lambda: MaxAliasesLimiter(max_alias_count=20),
            _ViewerMutationGuard,
            lambda: MaskErrors(should_mask_error=lambda e: not _public(e)),
        ],
    )
