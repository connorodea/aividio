"""Dialogues slice: multi-speaker podcast/dialogue and AI news scripts in GraphQL parity with REST."""

import uuid
from datetime import datetime

import strawberry

from video_studio import dialogue_api
from video_studio.dialogue import DialogueTurn, NewsSource, SpeakerSpec
from video_studio.gql.context import ArgumentError, Info, from_rest, rest


@strawberry.type
class DialogueSpeaker:
    id: str
    name: str
    voice: str
    speed: float
    role: str | None
    accent_color: str | None

    @classmethod
    def of(cls, out: SpeakerSpec) -> "DialogueSpeaker":
        return from_rest(cls, out)


@strawberry.type
class DialogueTurnItem:
    speaker: str
    text: str
    visual_note: str | None
    pause_ms: int
    source_ids: list[str]

    @classmethod
    def of(cls, out: DialogueTurn) -> "DialogueTurnItem":
        return from_rest(cls, out, source_ids=list(out.source_ids))


@strawberry.type
class DialogueSource:
    id: str
    title: str
    url: str
    publisher: str
    published_at: str | None
    summary: str
    retrieved_at: str | None
    sha256: str | None

    @classmethod
    def of(cls, out: NewsSource) -> "DialogueSource":
        return from_rest(cls, out)


@strawberry.type
class DialogueScript:
    id: uuid.UUID
    mode: str
    topic: str
    title: str
    speakers: list[DialogueSpeaker]
    turns: list[DialogueTurnItem]
    sources: list[DialogueSource]
    description: str
    provider: str
    job_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def of(cls, out: dialogue_api.DialogueOut) -> "DialogueScript":
        return from_rest(
            cls,
            out,
            speakers=[DialogueSpeaker.of(s) for s in out.speakers],
            turns=[DialogueTurnItem.of(t) for t in out.turns],
            sources=[DialogueSource.of(s) for s in out.sources],
        )


@strawberry.type
class DialogueQuery:
    @strawberry.field
    def dialogue(self, info: Info, id: uuid.UUID) -> DialogueScript:
        return DialogueScript.of(rest(dialogue_api.get_dialogue, id, info.context.tenant_id, info.context.db))

    @strawberry.field
    def dialogues(self, info: Info, mode: str | None = None, limit: int = 50) -> list[DialogueScript]:
        if not 1 <= limit <= 100:
            raise ArgumentError("limit must be between 1 and 100")
        if mode is not None and mode not in ("dialogue", "news"):
            raise ArgumentError("mode must be 'dialogue' or 'news'")
        outs = rest(
            dialogue_api.list_dialogues,
            info.context.tenant_id,
            info.context.db,
            mode=mode,
            limit=limit,
        )
        return [DialogueScript.of(o) for o in outs]


@strawberry.type
class DialogueMutation:
    @strawberry.mutation
    def delete_dialogue(self, info: Info, id: uuid.UUID) -> bool:
        rest(dialogue_api.delete_dialogue, id, info.context.tenant_id, info.context.db)
        return True


QUERY = DialogueQuery
MUTATION = DialogueMutation
