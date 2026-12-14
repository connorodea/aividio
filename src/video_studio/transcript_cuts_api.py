"""Transcript view, configurable per-language filler catalog, and word-deletion cut child jobs (VS-08-001, VS-08-002).

Routes:
  GET  /v1/transcript-cuts/fillers              Built-in per-language single-word and phrase filler lexicons
  GET  /v1/jobs/{job_id}/transcript             Dashboard transcript view: indexed words, cut status, EDL, captions
  POST /v1/jobs/{job_id}/transcript/cuts/preview  Dry-run cut plan (no job or quota spent)
  POST /v1/jobs/{job_id}/transcript/cuts        Produce a child job (`source_job_id`) with deleted words / fillers cut
"""

import json
import uuid
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select

from video_studio.config import get_settings
from video_studio.db import Job, JobStatus, Upload, UploadStatus
from video_studio.edit_ops import Edl, Word
from video_studio.observability import audit
from video_studio.storage import job_dir
from video_studio.transcript_cuts import (
    _VALID_FPS,
    FillerConfig,
    TranscriptCutRequest,
    default_fillers_catalog,
    plan_transcript_cuts,
)

_CUT_JOB_REUSE = ("media.json", "silences.json", "words.json", "speakers.json")


class TranscriptCutCreate(BaseModel):
    """Parameters for removing filler words, retakes, silences, or specific transcript words/spans."""

    model_config = ConfigDict(extra="forbid")

    deleted_word_indices: list[int] = Field(
        default_factory=list,
        max_length=2000,
        description="0-based source transcript word indices to delete from the video",
    )
    deleted_time_ranges_ms: list[tuple[int, int]] = Field(
        default_factory=list,
        max_length=500,
        description="explicit source [start_ms, end_ms] spans to cut",
    )
    remove_fillers: bool = Field(
        default=False,
        description="remove filler words and phrases using the configured language lexicon",
    )
    filler_words: list[str] = Field(
        default_factory=list,
        max_length=100,
        description="extra single-word or multi-word filler phrases to remove",
    )
    replace_default_fillers: bool = Field(
        default=False,
        description="when true, remove only filler_words instead of built-in defaults",
    )
    filler_language: str | None = Field(
        default=None,
        pattern=r"^[a-zA-Z]{2,3}(?:[-_][a-zA-Z0-9]{2,8})?$",
        description="language tag for built-in fillers (defaults to job transcript language)",
    )
    max_phrase_gap_ms: int = Field(default=300, ge=0, le=2000)
    remove_retakes: bool = Field(
        default=False,
        description="remove abandoned repeated takes (keeping the final take)",
    )
    remove_silences: bool = Field(
        default=False,
        description="shorten long pauses between words",
    )
    min_silence_ms: int = Field(default=400, ge=100, le=5000)
    keep_pad_ms: int = Field(default=80, ge=0, le=500)
    burn_captions: bool = Field(default=True, description="burn re-timed captions onto the cut video")
    style: str | None = Field(default=None, description="optional caption style id from GET /v1/caption-styles")
    fps: int | None = Field(default=None, description="optional output frame rate (24, 25, 30, 50, or 60)")
    max_caption_words: int = Field(default=5, ge=1, le=12)
    max_caption_gap_ms: int = Field(default=450, ge=0, le=3000)

    @field_validator("filler_words")
    @classmethod
    def _clean_filler_words(cls, v: list[str]) -> list[str]:
        cleaned: list[str] = []
        for entry in v:
            item = " ".join(str(entry).split())
            if not item:
                raise ValueError("filler_words entries must not be blank")
            if len(item) > 80:
                raise ValueError("filler_words entries must be at most 80 characters")
            cleaned.append(item)
        return cleaned

    @field_validator("fps")
    @classmethod
    def _valid_fps(cls, v: int | None) -> int | None:
        if v is not None and v not in _VALID_FPS:
            raise ValueError(f"fps must be one of {sorted(_VALID_FPS)}")
        return v

    @field_validator("style")
    @classmethod
    def _valid_style(cls, v: str | None) -> str | None:
        if v is None:
            return None
        from video_studio.caption_styles import STYLES, is_known_style

        if not is_known_style(v):
            raise ValueError(f"unknown caption style; choose one of {', '.join(STYLES)}")
        return v

    @model_validator(mode="after")
    def _has_action(self) -> "TranscriptCutCreate":
        if not (
            self.deleted_word_indices
            or self.deleted_time_ranges_ms
            or self.remove_fillers
            or self.remove_retakes
            or self.remove_silences
        ):
            raise ValueError(
                "specify at least one cut action: deleted_word_indices, deleted_time_ranges_ms, "
                "remove_fillers, remove_retakes, or remove_silences"
            )
        if self.filler_words and not self.remove_fillers:
            self.remove_fillers = True
        return self


def _snap_fps(raw_fps: float | int | None) -> int:
    if raw_fps is None or raw_fps <= 0:
        return 30
    rounded = round(float(raw_fps))
    if rounded in _VALID_FPS:
        return rounded
    return min(_VALID_FPS, key=lambda candidate: abs(candidate - float(raw_fps)))


def _load_job_transcript_artifacts(
    src: Path,
) -> tuple[list[Word], str, dict[str, Any], list[tuple[int, int]], list[int] | None]:
    words_path = src / "words.json"
    media_path = src / "media.json"
    if not words_path.is_file():
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "this job does not have a word-level transcript (only uploaded-video jobs support transcript cuts)",
        )
    if not media_path.is_file():
        raise HTTPException(status.HTTP_409_CONFLICT, "source media metadata is missing for this job")
    raw_words = json.loads(words_path.read_text(encoding="utf-8"))
    words = [Word(str(w["text"]), int(w["start_ms"]), int(w["end_ms"])) for w in raw_words.get("words", [])]
    language = str(raw_words.get("language") or "en")
    media = json.loads(media_path.read_text(encoding="utf-8"))
    silences_path = src / "silences.json"
    silences = (
        [(int(a), int(b)) for a, b in json.loads(silences_path.read_text(encoding="utf-8"))]
        if silences_path.is_file()
        else []
    )
    speakers_path = src / "speakers.json"
    speakers: list[int] | None = None
    if speakers_path.is_file():
        labels = json.loads(speakers_path.read_text(encoding="utf-8")).get("labels")
        if isinstance(labels, list) and len(labels) == len(words):
            speakers = [int(x) for x in labels]
    return words, language, media, silences, speakers


def _build_cut_request(body: TranscriptCutCreate, language: str, default_fps: int) -> TranscriptCutRequest:
    lang = body.filler_language or language or "en"
    f_cfg = FillerConfig(
        language=lang,
        extra_fillers=tuple(body.filler_words),
        replace_defaults=body.replace_default_fillers,
        max_phrase_gap_ms=body.max_phrase_gap_ms,
    )
    return TranscriptCutRequest(
        language=lang,
        remove_fillers=body.remove_fillers,
        filler_config=f_cfg,
        remove_retakes=body.remove_retakes,
        remove_silences=body.remove_silences,
        min_silence_ms=body.min_silence_ms,
        keep_pad_ms=body.keep_pad_ms,
        deleted_word_indices=tuple(body.deleted_word_indices),
        deleted_time_ranges_ms=tuple((int(a), int(b)) for a, b in body.deleted_time_ranges_ms),
        fps=body.fps or default_fps,
        max_caption_words=body.max_caption_words,
        max_caption_gap_ms=body.max_caption_gap_ms,
    )


def _word_status_from_edl(word: Word, edl: Edl | None) -> tuple[bool, str | None]:
    if edl is None:
        return True, None
    mid = (word.start_ms + word.end_ms) // 2
    if any(seg.src_start_ms <= mid < seg.src_end_ms for seg in edl.segments):
        return True, None
    for rem in edl.removals:
        if rem.start_ms <= mid < rem.end_ms:
            return False, rem.reason
    for rem in edl.removals:
        if rem.start_ms < word.end_ms and rem.end_ms > word.start_ms:
            return False, rem.reason
    return False, "removed"


def build_router() -> APIRouter:
    from video_studio.api import (
        DbSession,
        JobOut,
        TenantId,
        _admit_or_429,
        _enqueue_all,
        _link_or_copy,
        _out,
        _owned_job,
        _require_files,
        _require_storage,
    )
    from video_studio.db import Tenant
    from video_studio.usage import plan_for

    router = APIRouter()

    @router.get("/v1/transcript-cuts/fillers")
    def list_filler_words(
        _tenant_id: TenantId,
        language: Annotated[str | None, Query(max_length=24, description="optional ISO/BCP-47 language tag")] = None,
    ) -> dict[str, Any]:
        """List built-in configurable filler words and multi-word phrases per language."""
        try:
            return default_fillers_catalog(language)
        except LookupError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc

    @router.get("/v1/jobs/{job_id}/transcript")
    def get_job_transcript(job_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> dict[str, Any]:
        """Dashboard transcript view: indexed source words, cut/kept state, output words, turns, EDL, and captions."""
        parent = _owned_job(db, tenant_id, job_id)
        _require_files(parent)
        if parent.status != JobStatus.SUCCEEDED:
            raise HTTPException(status.HTTP_409_CONFLICT, "only succeeded jobs have a transcript view")
        src = job_dir(get_settings().data_dir, tenant_id, parent.id)
        words, language, media, _silences, speakers = _load_job_transcript_artifacts(src)

        edl_path = src / "edl.json"
        edl = Edl.from_json(json.loads(edl_path.read_text(encoding="utf-8"))) if edl_path.is_file() else None
        source_duration_ms = int(media.get("duration_ms") or (edl.source_duration_ms if edl else 0))
        after_duration_ms = edl.duration_ms if edl else source_duration_ms
        removed_duration_ms = max(0, source_duration_ms - after_duration_ms)

        indexed_words: list[dict[str, Any]] = []
        for idx, w in enumerate(words):
            kept, reason = _word_status_from_edl(w, edl)
            indexed_words.append(
                {
                    "index": idx,
                    "text": w.text,
                    "start_ms": w.start_ms,
                    "end_ms": w.end_ms,
                    "kept": kept,
                    "removed_reason": reason,
                    "speaker": speakers[idx] if speakers is not None else 0,
                }
            )

        transcript_path = src / "transcript.json"
        transcript_data = json.loads(transcript_path.read_text(encoding="utf-8")) if transcript_path.is_file() else {}
        captions: list[dict[str, Any]] = []
        tl_path = src / "timeline.json"
        if tl_path.is_file():
            tl_raw = json.loads(tl_path.read_text(encoding="utf-8"))
            captions = [item for item in tl_raw.get("items", []) if item.get("type") == "caption"]

        return {
            "job_id": str(parent.id),
            "source_job_id": str(parent.source_job_id) if parent.source_job_id else None,
            "source_upload_id": str(parent.source_upload_id) if parent.source_upload_id else None,
            "language": language,
            "before_duration_ms": source_duration_ms,
            "after_duration_ms": after_duration_ms,
            "removed_duration_ms": removed_duration_ms,
            "fps": _snap_fps(media.get("fps")),
            "speakers": transcript_data.get("speakers", 1 if words else 0),
            "words": indexed_words,
            "output_words": transcript_data.get("words", []),
            "turns": transcript_data.get("turns", []),
            "cut_list": edl.to_json() if edl is not None else None,
            "captions": captions,
        }

    @router.post("/v1/jobs/{job_id}/transcript/cuts/preview")
    def preview_transcript_cuts(
        job_id: uuid.UUID,
        body: TranscriptCutCreate,
        tenant_id: TenantId,
        db: DbSession,
    ) -> dict[str, Any]:
        """Dry-run a filler/retake/word-deletion cut plan without creating a job or charging quota."""
        parent = _owned_job(db, tenant_id, job_id)
        _require_files(parent)
        if parent.status != JobStatus.SUCCEEDED:
            raise HTTPException(status.HTTP_409_CONFLICT, "only succeeded jobs can be previewed for transcript cuts")
        src = job_dir(get_settings().data_dir, tenant_id, parent.id)
        words, language, media, silences, _speakers = _load_job_transcript_artifacts(src)
        source_duration_ms = int(media["duration_ms"])
        default_fps = _snap_fps(media.get("fps"))
        req = _build_cut_request(body, language, default_fps)
        try:
            plan = plan_transcript_cuts(words, source_duration_ms, silences=silences, request=req)
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
        if words and not plan.kept_words_output:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "cut would remove every word in the transcript; keep at least one word",
            )
        return {
            "job_id": str(parent.id),
            "language": req.language,
            "fps": plan.fps,
            "before_duration_ms": plan.before_duration_ms,
            "after_duration_ms": plan.after_duration_ms,
            "removed_duration_ms": plan.removed_duration_ms,
            "max_boundary_drift_ms": plan.max_boundary_drift_ms,
            "cut_list": plan.edl.to_json(),
            "kept_words": [
                {"text": w.text, "start_ms": w.start_ms, "end_ms": w.end_ms} for w in plan.kept_words_output
            ],
            "captions": [c.model_dump(mode="json") for c in plan.captions],
        }

    @router.post("/v1/jobs/{job_id}/transcript/cuts", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
    def create_transcript_cut_job(
        job_id: uuid.UUID,
        body: TranscriptCutCreate,
        tenant_id: TenantId,
        db: DbSession,
    ) -> JobOut:
        """Delete transcript words / fillers / retakes and queue a child job with those spans cut."""
        _require_storage()
        parent = _owned_job(db, tenant_id, job_id)
        _require_files(parent)
        if parent.status != JobStatus.SUCCEEDED:
            raise HTTPException(status.HTTP_409_CONFLICT, "only succeeded jobs can be cut by transcript")
        if parent.source_upload_id is None:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "transcript video cuts require a job created from an uploaded video",
            )

        upload = db.execute(
            select(Upload).where(Upload.id == parent.source_upload_id, Upload.tenant_id == tenant_id).with_for_update()
        ).scalar_one_or_none()
        if upload is None or upload.status != UploadStatus.READY:
            db.rollback()
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "the uploaded source video is no longer available; upload it again",
            )

        s = get_settings()
        src = job_dir(s.data_dir, tenant_id, parent.id)
        words, language, media, silences, _speakers = _load_job_transcript_artifacts(src)
        source_duration_ms = int(media["duration_ms"])
        default_fps = _snap_fps(media.get("fps"))
        req = _build_cut_request(body, language, default_fps)
        try:
            plan = plan_transcript_cuts(words, source_duration_ms, silences=silences, request=req)
        except ValueError as exc:
            db.rollback()
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
        if words and not plan.kept_words_output:
            db.rollback()
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "cut would remove every word in the transcript; keep at least one word",
            )

        tenant = db.get_one(Tenant, tenant_id)
        max_video_ms = plan_for(tenant).max_video_seconds * 1000
        if plan.after_duration_ms > max_video_ms:
            db.rollback()
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                f"cut video would be {plan.after_duration_ms / 1000:.1f}s, exceeding this plan's "
                f"{plan_for(tenant).max_video_seconds}s limit",
            )

        _admit_or_429(db, tenant_id)
        cut_payload = body.model_dump(mode="json")
        cut_payload["language"] = req.language
        cut_payload["fps"] = req.fps
        child = Job(
            tenant_id=tenant_id,
            topic=parent.topic,
            template=body.style or parent.template,
            kind="transcript_cut",
            source_job_id=parent.id,
            source_upload_id=upload.id,
            options={"transcript_cut": cut_payload},
        )
        db.add(child)
        db.flush()

        dst = job_dir(s.data_dir, tenant_id, child.id)
        dst.mkdir(parents=True, exist_ok=True)
        for name in _CUT_JOB_REUSE:
            if (src / name).is_file():
                _link_or_copy(src / name, dst / name)
        (dst / "cut_request.json").write_text(json.dumps(cut_payload, indent=2, sort_keys=True), encoding="utf-8")

        db.commit()
        _enqueue_all(db, [child])
        audit(
            "job.transcript_cut",
            job_id=str(child.id),
            source_job_id=str(parent.id),
            deleted_words=len(body.deleted_word_indices),
            removed_ms=plan.removed_duration_ms,
        )
        db.refresh(child)
        return _out(child)

    return router
