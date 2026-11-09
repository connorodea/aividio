"""Magic Clips (S11): the best clip windows of a long video's transcript, each with a title and a virality score.

  POST /v1/clips/suggest   {srt | segments, min_seconds 15-300, max_seconds 15-300, count 1-20}

Pure text work on the transcript the caller sends, so it is synchronous and spends no provider money.
"""

from fastapi import APIRouter
from pydantic import BaseModel, Field, model_validator

from video_studio.api import TenantId, _unprocessable
from video_studio.clips import MAX_CLIP_S, MIN_CLIP_S, Segment, check_bounds, find_clips, parse_srt
from video_studio.observability import audit

router = APIRouter()

_MAX_SRT_CHARS = 2_000_000
_MAX_SEGMENTS = 20_000


class SegmentIn(BaseModel):
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    text: str = Field(max_length=5000)


class ClipSuggest(BaseModel):
    srt: str | None = Field(default=None, max_length=_MAX_SRT_CHARS)
    segments: list[SegmentIn] | None = Field(default=None, max_length=_MAX_SEGMENTS)
    min_seconds: int = Field(default=20, ge=MIN_CLIP_S, le=MAX_CLIP_S)
    max_seconds: int = Field(default=60, ge=MIN_CLIP_S, le=MAX_CLIP_S)
    count: int = Field(default=5, ge=1, le=20)

    @model_validator(mode="after")
    def _one_source(self) -> "ClipSuggest":
        if (self.srt is None) == (self.segments is None):
            raise ValueError("send exactly one of srt or segments")
        if self.min_seconds > self.max_seconds:
            raise ValueError("min_seconds is above max_seconds")
        return self


class ViralityOut(BaseModel):
    total: int
    shareability: int
    hook_strength: int
    story_quality: int
    emotional_impact: int


class ClipOut(BaseModel):
    start_ms: int
    end_ms: int
    title: str
    text: str
    score: float
    reasons: list[str]
    virality: ViralityOut


class ClipSuggestOut(BaseModel):
    clips: list[ClipOut]


@router.post("/v1/clips/suggest", response_model=ClipSuggestOut)
def suggest_clips(body: ClipSuggest, _tenant_id: TenantId) -> ClipSuggestOut:
    """Best `count` non-overlapping windows, highest score first by position. `virality` is 0-100 per part
    (shareability, hook_strength, story_quality, emotional_impact) and a weighted total."""
    check_bounds(body.min_seconds, body.max_seconds)
    if body.srt is not None:
        try:
            segments = parse_srt(body.srt)
        except ValueError as exc:
            raise _unprocessable("srt", str(exc)) from exc
    else:
        segments = [Segment(s.start_ms, s.end_ms, s.text) for s in body.segments or []]
    if not segments:
        raise _unprocessable("srt" if body.srt is not None else "segments", "the transcript has no cues")
    clips = find_clips(segments, body.min_seconds, body.max_seconds, body.count)
    audit("clips.suggested", cues=len(segments), clips=len(clips))
    return ClipSuggestOut(clips=[ClipOut(**c.as_dict()) for c in clips])
