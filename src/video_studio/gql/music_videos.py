"""Music videos slice: beat-synced and ASR lyric-captioned music video projects in GraphQL parity with REST."""

import uuid
from datetime import datetime

import strawberry
from strawberry.scalars import JSON

from video_studio import music_video as mv
from video_studio import music_video_api
from video_studio.gql.context import ArgumentError, Info, from_rest, rest


@strawberry.type
class BeatSection:
    index: int
    start_s: float
    end_s: float
    duration_s: float
    mean_energy: float

    @classmethod
    def of(cls, out: mv.BeatSectionOut) -> "BeatSection":
        return from_rest(cls, out)


@strawberry.type
class BeatAnalysis:
    engine: str
    license: str
    librosa_version: str | None
    duration_s: float
    sample_rate: int
    tempo_bpm: float
    beat_count: int
    beat_times: list[float]
    onset_strength_mean: float
    onset_strength_max: float
    sections: list[BeatSection]

    @classmethod
    def of(cls, out: mv.BeatAnalysisOut) -> "BeatAnalysis":
        return from_rest(
            cls,
            out,
            beat_times=list(out.beat_times),
            sections=[BeatSection.of(s) for s in out.sections],
        )


@strawberry.type
class BeatCut:
    index: int
    start_frame: int
    end_frame: int
    start_ms: int
    end_ms: int
    duration_ms: int
    beat_time_s: float | None
    beat_delta_frames: float | None
    beat_delta_ms: float | None
    scene_media_id: str | None
    motion: str
    transition: str

    @classmethod
    def of(cls, out: mv.BeatCutOut) -> "BeatCut":
        return from_rest(cls, out)


@strawberry.type
class BeatAlignment:
    fps: int
    frame_duration_ms: float
    beat_count: int
    cut_count: int
    interior_cut_count: int
    max_error_frames: float
    max_error_ms: float
    within_one_frame: bool

    @classmethod
    def of(cls, out: mv.BeatAlignmentReport) -> "BeatAlignment":
        return from_rest(cls, out)


@strawberry.type
class LyricWord:
    text: str
    start_ms: int
    end_ms: int

    @classmethod
    def of(cls, out: mv.LyricWordOut) -> "LyricWord":
        return from_rest(cls, out)


@strawberry.type
class LyricCue:
    index: int
    text: str
    start_ms: int
    end_ms: int
    duration_ms: int
    words: list[LyricWord]

    @classmethod
    def of(cls, out: mv.LyricCueOut) -> "LyricCue":
        return from_rest(cls, out, words=[LyricWord.of(w) for w in out.words])


@strawberry.type
class LyricsData:
    synced: bool
    timing_source: str
    language: str | None
    word_count: int
    cue_count: int
    words: list[LyricWord]
    cues: list[LyricCue]

    @classmethod
    def of(cls, out: mv.LyricsDataOut) -> "LyricsData":
        return from_rest(
            cls,
            out,
            words=[LyricWord.of(w) for w in out.words],
            cues=[LyricCue.of(c) for c in out.cues],
        )


@strawberry.type
class MusicVideoProject:
    id: uuid.UUID
    title: str
    audio_source_kind: str
    audio_media_id: uuid.UUID | None
    licensed_track_id: str | None
    audio_provenance: JSON
    beat_analysis: BeatAnalysis
    beat_cuts: list[BeatCut]
    alignment: BeatAlignment
    lyrics: LyricsData
    options: JSON
    job_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def of(cls, out: music_video_api.MusicVideoOut) -> "MusicVideoProject":
        return from_rest(
            cls,
            out,
            beat_analysis=BeatAnalysis.of(out.beat_analysis),
            beat_cuts=[BeatCut.of(c) for c in out.beat_cuts],
            alignment=BeatAlignment.of(out.alignment),
            lyrics=LyricsData.of(out.lyrics),
        )


@strawberry.type
class MusicVideoQuery:
    @strawberry.field
    def music_video(self, info: Info, id: uuid.UUID) -> MusicVideoProject:
        return MusicVideoProject.of(rest(music_video_api.get_music_video, id, info.context.tenant_id, info.context.db))

    @strawberry.field
    def music_videos(self, info: Info, limit: int = 50) -> list[MusicVideoProject]:
        if not 1 <= limit <= 100:
            raise ArgumentError("limit must be between 1 and 100")
        outs = rest(music_video_api.list_music_videos, info.context.tenant_id, info.context.db, limit=limit)
        return [MusicVideoProject.of(o) for o in outs]


@strawberry.type
class MusicVideoMutation:
    @strawberry.mutation
    def delete_music_video(self, info: Info, id: uuid.UUID) -> bool:
        rest(music_video_api.delete_music_video, id, info.context.tenant_id, info.context.db)
        return True


QUERY = MusicVideoQuery
MUTATION = MusicVideoMutation
