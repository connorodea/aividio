"""Channels slice: channel profiles and publications through the REST handlers."""

import uuid
from datetime import datetime

import strawberry
from strawberry.scalars import JSON

from video_studio import channel_api, publication_api
from video_studio.db import PublicationState
from video_studio.gql.context import ArgumentError, Info, body, from_rest, rest


@strawberry.type
class Channel:
    id: uuid.UUID
    slug: str
    name: str
    version: int
    youtube_channel_id: str | None
    credential: JSON
    config: JSON
    created_at: datetime
    updated_at: datetime

    @classmethod
    def of(cls, out: channel_api.ChannelOut) -> "Channel":
        return from_rest(cls, out)


@strawberry.type
class ChannelVersion:
    version: int
    config: JSON
    created_at: datetime


@strawberry.type
class Publication:
    id: uuid.UUID
    channel_id: uuid.UUID
    job_id: uuid.UUID | None
    platform: str
    state: str
    metadata: JSON
    metadata_version: int
    artifact_sha256: str
    approved_metadata_version: int | None
    approved_at: datetime | None
    publish_at: datetime | None
    publish_at_local: str | None
    display_timezone: str
    external_video_id: str | None
    post_url: str | None
    has_upload_session: bool
    attempts: int
    next_attempt_at: datetime | None
    last_error: str | None
    last_error_kind: str | None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def of(cls, out: publication_api.PublicationOut) -> "Publication":
        return from_rest(cls, out, state=out.state.value)


_PLATFORMS = ("youtube", "tiktok", "instagram", "x", "linkedin")


@strawberry.type
class ChannelQuery:
    @strawberry.field
    def channels(self, info: Info) -> list[Channel]:
        return [Channel.of(o) for o in rest(channel_api.list_channels, info.context.tenant_id, info.context.db)]

    @strawberry.field
    def channel(self, info: Info, id: uuid.UUID) -> Channel:
        return Channel.of(rest(channel_api.get_channel, id, info.context.tenant_id, info.context.db))

    @strawberry.field
    def channel_version(self, info: Info, id: uuid.UUID, version: int) -> ChannelVersion:
        row = rest(channel_api.get_channel_version, id, version, info.context.tenant_id, info.context.db)
        return from_rest(ChannelVersion, row)

    @strawberry.field
    def publications(
        self,
        info: Info,
        channel_id: uuid.UUID | None = None,
        state: str | None = None,
        platform: str | None = None,
        limit: int = 100,
    ) -> list[Publication]:
        if not 1 <= limit <= 500:
            raise ArgumentError("limit must be between 1 and 500")
        try:
            wanted = PublicationState(state) if state is not None else None
        except ValueError:
            choices = ", ".join(s.value for s in PublicationState)
            raise ArgumentError(f"unknown publication state; choose one of {choices}") from None
        if platform is not None and platform not in _PLATFORMS:
            choices = ", ".join(_PLATFORMS)
            raise ArgumentError(f"unknown publication platform; choose one of {choices}")
        outs = rest(
            publication_api.list_publications,
            info.context.tenant_id,
            info.context.db,
            channel_id=channel_id,
            state=wanted,
            platform=platform,
            limit=limit,
        )
        return [Publication.of(o) for o in outs]

    @strawberry.field
    def publication(self, info: Info, id: uuid.UUID) -> Publication:
        return Publication.of(rest(publication_api.get_publication, id, info.context.tenant_id, info.context.db))


@strawberry.type
class ChannelMutation:
    @strawberry.mutation
    def create_channel(
        self,
        info: Info,
        slug: str,
        name: str,
        youtube_channel_id: str | None = strawberry.UNSET,
        config: JSON | None = strawberry.UNSET,
    ) -> Channel:
        req = body(
            channel_api.ChannelCreate, slug=slug, name=name, youtube_channel_id=youtube_channel_id, config=config
        )
        return Channel.of(rest(channel_api.create_channel, req, info.context.tenant_id, info.context.db))

    @strawberry.mutation
    def update_channel(
        self,
        info: Info,
        id: uuid.UUID,
        name: str | None = strawberry.UNSET,
        youtube_channel_id: str | None = strawberry.UNSET,
        config: JSON | None = strawberry.UNSET,
    ) -> Channel:
        req = body(channel_api.ChannelPatch, name=name, youtube_channel_id=youtube_channel_id, config=config)
        return Channel.of(rest(channel_api.patch_channel, id, req, info.context.tenant_id, info.context.db))

    @strawberry.mutation
    def submit_publication(self, info: Info, id: uuid.UUID) -> Publication:
        out = rest(publication_api.submit_publication, id, info.context.tenant_id, info.context.db)
        return Publication.of(out)

    @strawberry.mutation
    def approve_publication(
        self, info: Info, id: uuid.UUID, metadata_version: int, artifact_sha256: str
    ) -> Publication:
        req = body(publication_api.Approval, metadata_version=metadata_version, artifact_sha256=artifact_sha256)
        out = rest(publication_api.approve_publication, id, req, info.context.tenant_id, info.context.db)
        return Publication.of(out)

    @strawberry.mutation
    def schedule_publication(self, info: Info, id: uuid.UUID, publish_at: datetime | None) -> Publication:
        """Set publish_at, or clear it with null (REST PATCH with only publish_at)."""
        req = body(publication_api.PublicationPatch, publish_at=publish_at)
        out = rest(publication_api.patch_publication, id, req, info.context.tenant_id, info.context.db)
        return Publication.of(out)


QUERY = ChannelQuery
MUTATION = ChannelMutation
