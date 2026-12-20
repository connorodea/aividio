"""AI music generation GraphQL slice: commercial model catalog, estimates, tracks, and generation (VS-10-007)."""

from __future__ import annotations

import uuid

import strawberry
from strawberry.scalars import JSON

from video_studio import music_api
from video_studio.gql.context import Info, body, from_rest, rest


@strawberry.type
class MusicModel:
    id: str
    name: str
    provider: str
    upstream_model: str
    commercial_use_permitted: bool
    license_id: str
    license_summary: str
    license_doc: str
    paid: bool
    unit: str
    unit_price_usd: float | None
    price_env_var: str | None
    price_reason: str | None
    configured: bool
    config_reason: str | None
    min_duration_s: int
    max_duration_s: int
    instrumental_only: bool
    supports_seed: bool
    supports_bpm: bool
    description: str

    @classmethod
    def of(cls, out: music_api.MusicModelOut) -> MusicModel:
        return from_rest(cls, out)


@strawberry.type
class MusicModelsCatalog:
    models: list[MusicModel]
    blocked_non_commercial_models: list[str]
    license_doc: str
    copyright_policy: str
    plan: str
    max_duration_s: int
    monthly_tracks_used: int
    monthly_tracks_limit: int
    remaining_tracks: int

    @classmethod
    def of(cls, out: music_api.MusicModelsResponseOut) -> MusicModelsCatalog:
        return from_rest(cls, out, models=[MusicModel.of(m) for m in out.models])


@strawberry.type
class MusicEstimate:
    model_id: str
    provider: str
    upstream_model: str
    commercial_use_permitted: bool
    license_id: str
    license_summary: str
    license_doc: str
    prompt: str
    mood: str
    genre: str
    bpm: int
    duration_s: int
    instrumental: bool
    paid: bool
    requires_approval: bool
    configured: bool
    config_reason: str | None
    unit_price_usd: float | None
    estimated_usd: float | None
    price_reason: str | None
    max_usd_per_track: float
    plan: str
    monthly_tracks_used: int
    monthly_tracks_limit: int
    remaining_tracks: int

    @classmethod
    def of(cls, out: music_api.MusicEstimateOut) -> MusicEstimate:
        return from_rest(cls, out)


@strawberry.type
class MusicTrack:
    id: str
    tenant_id: str
    title: str
    prompt: str
    model_id: str
    provider: str
    upstream_model: str
    mood: str
    genre: str
    bpm: int
    seed: int
    instrumental: bool
    duration_ms: int
    sample_rate: int
    channels: int
    audio_codec: str
    content_type: str
    size_bytes: int
    sha256: str
    object_key: str
    commercial_use_permitted: bool
    license_id: str
    license_summary: str
    provenance: JSON
    cost_usd: float
    reservation_id: str | None
    media_id: str | None
    created_at: str

    @classmethod
    def of(cls, out: music_api.MusicTrackOut) -> MusicTrack:
        return from_rest(cls, out)


@strawberry.type
class MusicDeleteResult:
    deleted: bool
    track_id: str

    @classmethod
    def of(cls, out: music_api.MusicDeleteOut) -> MusicDeleteResult:
        return from_rest(cls, out)


@strawberry.type
class MusicQuery:
    @strawberry.field(description="List verified commercial-use AI music models and tenant quota state.")
    def music_models(self, info: Info) -> MusicModelsCatalog:
        out = rest(music_api.get_music_models, info.context.tenant_id, info.context.db)
        return MusicModelsCatalog.of(out)

    @strawberry.field(description="List generated AI music tracks for the authenticated tenant.")
    def music_tracks(
        self,
        info: Info,
        model_id: str | None = None,
        mood: str | None = None,
        genre: str | None = None,
        q: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[MusicTrack]:
        rows = rest(
            music_api.list_tracks,
            info.context.tenant_id,
            info.context.db,
            model_id=model_id,
            mood=mood,
            genre=genre,
            q=q,
            limit=limit,
            offset=offset,
        )
        return [MusicTrack.of(r) for r in rows]

    @strawberry.field(description="Inspect one owned AI music track (404 for another tenant's track).")
    def music_track(self, info: Info, track_id: uuid.UUID) -> MusicTrack:
        out = rest(music_api.get_track, track_id, info.context.tenant_id, info.context.db)
        return MusicTrack.of(out)


@strawberry.type
class MusicMutation:
    @strawberry.mutation(description="Dry-run estimate for an AI music generation request.")
    def estimate_music(
        self,
        info: Info,
        prompt: str,
        model_id: str = "procedural-music-v1",
        duration_s: int = 15,
        mood: str = "upbeat",
        genre: str = "electronic",
        bpm: int | None = None,
        instrumental: bool = True,
    ) -> MusicEstimate:
        req = body(
            music_api.MusicEstimateIn,
            prompt=prompt,
            model_id=model_id,
            duration_s=duration_s,
            mood=mood,
            genre=genre,
            bpm=bpm,
            instrumental=instrumental,
        )
        out = rest(music_api.post_music_estimate, req, info.context.tenant_id, info.context.db)
        return MusicEstimate.of(out)

    @strawberry.mutation(description="Generate a commercial-licensed original instrumental AI music track.")
    def generate_music_track(
        self,
        info: Info,
        prompt: str,
        title: str | None = None,
        model_id: str = "procedural-music-v1",
        duration_s: int = 15,
        mood: str = "upbeat",
        genre: str = "electronic",
        bpm: int | None = None,
        seed: int | None = None,
        instrumental: bool = True,
        approve_paid: bool = False,
        save_to_library: bool = True,
        idempotency_key: str | None = None,
    ) -> MusicTrack:
        req = body(
            music_api.MusicTrackCreateIn,
            prompt=prompt,
            title=title,
            model_id=model_id,
            duration_s=duration_s,
            mood=mood,
            genre=genre,
            bpm=bpm,
            seed=seed,
            instrumental=instrumental,
            approve_paid=approve_paid,
            save_to_library=save_to_library,
        )
        out = rest(
            music_api.post_music_track,
            req,
            info.context.tenant_id,
            info.context.db,
            idempotency_key=idempotency_key,
        )
        return MusicTrack.of(out)

    @strawberry.mutation(description="Delete an owned AI music track and its stored bytes.")
    def delete_music_track(self, info: Info, track_id: uuid.UUID) -> MusicDeleteResult:
        out = rest(music_api.delete_track, track_id, info.context.tenant_id, info.context.db)
        return MusicDeleteResult.of(out)


QUERY = MusicQuery
MUTATION = MusicMutation
