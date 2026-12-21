"""Localization, subtitle quality, glossary, and dubbing API routes.

GET    /v1/localize/languages
GET    /v1/glossaries
PUT    /v1/glossaries
POST   /v1/glossaries/terms
DELETE /v1/glossaries/terms/{src}
POST   /v1/subtitles/validate
GET    /v1/jobs/{job_id}/subtitles
POST   /v1/jobs/{job_id}/subtitles/validate
POST   /v1/jobs/{job_id}/subtitles/optimize
POST   /v1/jobs/{job_id}/dub
"""

import json
import logging
import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from video_studio import channels
from video_studio.captions import Cue, export_subtitles, parse_srt, parse_vtt
from video_studio.config import get_settings
from video_studio.db import Job, JobStatus
from video_studio.dubbing import BackgroundMode, ConsentAttestation, DubSegment
from video_studio.observability import audit
from video_studio.providers.base import ProviderError
from video_studio.storage import job_dir
from video_studio.subtitle_quality import NetflixLimits, optimize_subtitles, validate_subtitles
from video_studio.timeline import Timeline
from video_studio.translate import (
    CAPTION_LANGUAGES,
    MAX_GLOSSARY_TERMS,
    MAX_LINE_CHARS,
    GlossaryTerm,
    NoTranslator,
    clean_line,
    delete_glossary_term,
    list_languages,
    load_glossary,
    merge_glossaries,
    save_glossary,
    translate_localized,
    upsert_glossary_terms,
)

log = logging.getLogger(__name__)


class GlossaryTermIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    src: str = Field(min_length=1, max_length=120)
    tgt: str = Field(min_length=1, max_length=120)
    note: str = Field(default="", max_length=240)

    def to_term(self) -> GlossaryTerm:
        return GlossaryTerm.from_dict(self.model_dump())


class GlossaryPut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel_id: uuid.UUID | None = None
    terms: list[GlossaryTermIn] = Field(default_factory=list, max_length=MAX_GLOSSARY_TERMS)


class GlossaryTermsAdd(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel_id: uuid.UUID | None = None
    terms: list[GlossaryTermIn] = Field(min_length=1, max_length=MAX_GLOSSARY_TERMS)


class CueIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(max_length=500)
    start_ms: int = Field(ge=0)
    duration_ms: int = Field(gt=0)


class SubtitleLimitOverrides(BaseModel):
    model_config = ConfigDict(extra="forbid")

    language: str | None = Field(default=None, pattern=r"^[a-z]{2,3}$")
    max_chars_per_line: int | None = Field(default=None, ge=8, le=120)
    max_lines: int | None = Field(default=None, ge=1, le=4)
    min_duration_ms: int | None = Field(default=None, ge=100, le=5000)
    max_duration_ms: int | None = Field(default=None, ge=1000, le=30000)
    max_cps: float | None = Field(default=None, ge=4.0, le=60.0)
    forbid_orphan_words: bool | None = None

    def to_limits(self, default_language: str = "en") -> tuple[str, NetflixLimits]:
        lang = self.language or default_language
        return lang, NetflixLimits.for_language(
            lang,
            max_chars_per_line=self.max_chars_per_line,
            max_lines=self.max_lines,
            min_duration_ms=self.min_duration_ms,
            max_duration_ms=self.max_duration_ms,
            max_cps=self.max_cps,
            forbid_orphan_words=self.forbid_orphan_words,
        )


class SubtitleValidateRequest(SubtitleLimitOverrides):
    cues: list[CueIn] | None = Field(default=None, max_length=2000)
    content: str | None = Field(default=None, max_length=500_000)
    format: Literal["srt", "vtt"] = "srt"

    @model_validator(mode="after")
    def _one_source(self) -> "SubtitleValidateRequest":
        if self.cues is None and not self.content:
            raise ValueError("supply either 'cues' or 'content'")
        return self


class SubtitleOptimizeRequest(SubtitleLimitOverrides):
    llm_split: bool = False
    format: Literal["srt", "vtt", "ass"] = "srt"


class DubCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    language: str = Field(description="ISO 639-1 target language code")
    voice: str | None = Field(default=None, max_length=120)
    speed: float = Field(default=1.0, ge=0.7, le=1.3)
    min_speed: float = Field(default=0.85, ge=0.5, le=1.0)
    max_speed: float = Field(default=1.4, ge=1.0, le=2.5)
    two_pass: bool = True
    summarize: bool = True
    glossary: list[GlossaryTermIn] | None = Field(default=None, max_length=MAX_GLOSSARY_TERMS)
    channel_id: uuid.UUID | None = None
    translation_style: str | None = Field(default=None, max_length=200)
    preserve_background: BackgroundMode = "auto"
    include_original_audio: bool = True
    voice_match: bool = False
    consent_attestation: ConsentAttestation | None = None
    burn_subtitles: bool = False
    captions: list[str] | None = Field(default=None, min_length=1, max_length=500)

    @field_validator("language")
    @classmethod
    def _known_language(cls, v: str) -> str:
        if v not in CAPTION_LANGUAGES:
            raise ValueError(f"unknown dub language; choose one of {', '.join(sorted(CAPTION_LANGUAGES))}")
        return v

    @field_validator("captions")
    @classmethod
    def _clean_captions(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        lines = [clean_line(line) for line in v]
        for i, line in enumerate(lines):
            if not 1 <= len(line) <= MAX_LINE_CHARS:
                raise ValueError(f"caption {i} must be 1-{MAX_LINE_CHARS} characters after spaces are collapsed")
        return lines

    @model_validator(mode="after")
    def _check_consent(self) -> "DubCreate":
        if self.voice_match:
            if self.consent_attestation is None or not self.consent_attestation.attested:
                raise ValueError(
                    "voice_match requires consent_attestation with attested=true, "
                    "speaker_name, rights_holder, and statement"
                )
        return self


def _check_channel(db, tenant_id: uuid.UUID, channel_id: uuid.UUID | None) -> None:
    if channel_id is None:
        return
    if channels.owned(db, tenant_id, channel_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "channel not found")


def _job_cues(job: Job, src_dir) -> tuple[list[Cue], str, tuple[int, int]]:
    """Load timed subtitle cues, language, and (width, height) from a succeeded job's artifacts."""
    result = job.result or {}
    lang = str(result.get("caption_language") or result.get("language") or "en")
    size = (int(result.get("width") or 1080), int(result.get("height") or 1920))

    cap_json = src_dir / "captions.json"
    if cap_json.is_file():
        plan = json.loads(cap_json.read_text(encoding="utf-8"))
        cues = [
            Cue(
                text=" ".join(w["text"] for w in page.get("words", [])),
                start_ms=int(page["start_ms"]),
                duration_ms=max(1, int(page["end_ms"]) - int(page["start_ms"])),
            )
            for page in plan.get("pages", [])
            if page.get("words")
        ]
        if cues:
            return cues, lang, size

    tl_path = src_dir / "timeline.json"
    if tl_path.is_file():
        tl = Timeline.model_validate_json(tl_path.read_text(encoding="utf-8"))
        size = (tl.width, tl.height)
        cues = [Cue(text=c.text, start_ms=c.start_ms, duration_ms=max(1, c.duration_ms)) for c in tl.captions()]
        if cues:
            return cues, lang, size

    srt_path = src_dir / "captions.srt"
    if srt_path.is_file():
        cues = parse_srt(srt_path.read_text(encoding="utf-8"))
        if cues:
            return cues, lang, size

    raise HTTPException(status.HTTP_409_CONFLICT, "this job has no captions or subtitles")


def build_router() -> APIRouter:
    """Create the localization/subtitles/dubbing router without creating a top-level import cycle with api.py."""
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
        _unprocessable,
    )

    router = APIRouter()

    @router.get("/v1/localize/languages")
    def get_localize_languages(_tenant_id: TenantId) -> dict:
        return {"languages": list_languages()}

    @router.get("/v1/glossaries")
    def get_glossary_route(
        tenant_id: TenantId,
        db: DbSession,
        channel_id: Annotated[uuid.UUID | None, Query()] = None,
        include_default: Annotated[bool, Query()] = True,
    ) -> dict:
        _check_channel(db, tenant_id, channel_id)
        terms = load_glossary(
            get_settings().data_dir,
            tenant_id,
            channel_id=channel_id,
            include_tenant_default=include_default,
        )
        return {
            "scope": f"channel:{channel_id}" if channel_id else "tenant",
            "channel_id": str(channel_id) if channel_id else None,
            "terms": [t.to_dict() for t in terms],
        }

    @router.put("/v1/glossaries")
    def put_glossary_route(body: GlossaryPut, tenant_id: TenantId, db: DbSession) -> dict:
        _check_channel(db, tenant_id, body.channel_id)
        saved = save_glossary(
            get_settings().data_dir,
            tenant_id,
            [t.to_term() for t in body.terms],
            channel_id=body.channel_id,
        )
        audit("glossary.updated", channel_id=str(body.channel_id) if body.channel_id else None, count=len(saved))
        return {
            "scope": f"channel:{body.channel_id}" if body.channel_id else "tenant",
            "channel_id": str(body.channel_id) if body.channel_id else None,
            "terms": [t.to_dict() for t in saved],
        }

    @router.post("/v1/glossaries/terms", status_code=status.HTTP_201_CREATED)
    def add_glossary_terms_route(body: GlossaryTermsAdd, tenant_id: TenantId, db: DbSession) -> dict:
        _check_channel(db, tenant_id, body.channel_id)
        saved = upsert_glossary_terms(
            get_settings().data_dir,
            tenant_id,
            [t.to_term() for t in body.terms],
            channel_id=body.channel_id,
        )
        audit(
            "glossary.terms_added",
            channel_id=str(body.channel_id) if body.channel_id else None,
            count=len(body.terms),
        )
        return {
            "scope": f"channel:{body.channel_id}" if body.channel_id else "tenant",
            "channel_id": str(body.channel_id) if body.channel_id else None,
            "terms": [t.to_dict() for t in saved],
        }

    @router.delete("/v1/glossaries/terms/{src}")
    def delete_glossary_term_route(
        src: str,
        tenant_id: TenantId,
        db: DbSession,
        channel_id: Annotated[uuid.UUID | None, Query()] = None,
    ) -> dict:
        _check_channel(db, tenant_id, channel_id)
        removed, kept = delete_glossary_term(get_settings().data_dir, tenant_id, src, channel_id=channel_id)
        if not removed:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"glossary term {src!r} not found")
        audit("glossary.term_deleted", src=src, channel_id=str(channel_id) if channel_id else None)
        return {
            "deleted": src,
            "channel_id": str(channel_id) if channel_id else None,
            "terms": [t.to_dict() for t in kept],
        }

    @router.post("/v1/subtitles/validate")
    def validate_raw_subtitles_route(body: SubtitleValidateRequest, _tenant_id: TenantId) -> dict:
        if body.cues is not None:
            cues = [Cue(text=c.text, start_ms=c.start_ms, duration_ms=c.duration_ms) for c in body.cues]
        else:
            assert body.content is not None
            cues = parse_vtt(body.content) if body.format == "vtt" else parse_srt(body.content)
        lang, limits = body.to_limits("en")
        return validate_subtitles(cues, language=lang, limits=limits).to_dict()

    @router.post("/v1/jobs/{job_id}/subtitles/validate")
    def validate_job_subtitles_route(
        job_id: uuid.UUID,
        tenant_id: TenantId,
        db: DbSession,
        body: SubtitleLimitOverrides | None = None,
    ) -> dict:
        job = _owned_job(db, tenant_id, job_id)
        _require_files(job)
        if job.status != JobStatus.SUCCEEDED:
            raise HTTPException(status.HTTP_409_CONFLICT, "only succeeded jobs have subtitles to validate")
        cues, lang, _ = _job_cues(job, job_dir(get_settings().data_dir, tenant_id, job.id))
        overrides = body or SubtitleLimitOverrides()
        resolved_lang, limits = overrides.to_limits(lang)
        return validate_subtitles(cues, language=resolved_lang, limits=limits).to_dict()

    @router.get("/v1/jobs/{job_id}/subtitles")
    def export_job_subtitles_route(
        job_id: uuid.UUID,
        tenant_id: TenantId,
        db: DbSession,
        format: Annotated[Literal["srt", "vtt", "ass"], Query()] = "srt",
        reflow: Annotated[bool, Query()] = False,
        max_chars_per_line: Annotated[int | None, Query(ge=8, le=120)] = None,
    ) -> dict:
        job = _owned_job(db, tenant_id, job_id)
        _require_files(job)
        if job.status != JobStatus.SUCCEEDED:
            raise HTTPException(status.HTTP_409_CONFLICT, "only succeeded jobs have subtitles to export")
        cues, lang, (width, height) = _job_cues(job, job_dir(get_settings().data_dir, tenant_id, job.id))
        limits = NetflixLimits.for_language(lang, max_chars_per_line=max_chars_per_line)
        if reflow:
            cues, report = optimize_subtitles(cues, language=lang, limits=limits)
        else:
            report = validate_subtitles(cues, language=lang, limits=limits)
        content = export_subtitles(cues, format, width=width, height=height, language=lang, title=job.topic)
        return {
            "job_id": str(job.id),
            "format": format,
            "language": lang,
            "cue_count": len(cues),
            "content": content,
            "report": report.to_dict(),
        }

    @router.post("/v1/jobs/{job_id}/subtitles/optimize")
    def optimize_job_subtitles_route(
        job_id: uuid.UUID,
        tenant_id: TenantId,
        db: DbSession,
        body: SubtitleOptimizeRequest | None = None,
    ) -> dict:
        from video_studio.pipeline import build_script_provider

        job = _owned_job(db, tenant_id, job_id)
        _require_files(job)
        if job.status != JobStatus.SUCCEEDED:
            raise HTTPException(status.HTTP_409_CONFLICT, "only succeeded jobs have subtitles to optimize")
        cues, lang, (width, height) = _job_cues(job, job_dir(get_settings().data_dir, tenant_id, job.id))
        req = body or SubtitleOptimizeRequest()
        resolved_lang, limits = req.to_limits(lang)
        chat_json = None
        if req.llm_split:
            db.rollback()
            provider = build_script_provider(get_settings())
            chat_json = getattr(provider, "chat_json", None)
        optimized, report = optimize_subtitles(cues, language=resolved_lang, limits=limits, chat_json=chat_json)
        content = export_subtitles(
            optimized, req.format, width=width, height=height, language=resolved_lang, title=job.topic
        )
        return {
            "job_id": str(job.id),
            "format": req.format,
            "language": resolved_lang,
            "cues": [{"text": c.text, "start_ms": c.start_ms, "duration_ms": c.duration_ms} for c in optimized],
            "content": content,
            "report": report.to_dict(),
        }

    @router.post("/v1/jobs/{job_id}/dub", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
    def dub_job_route(job_id: uuid.UUID, body: DubCreate, tenant_id: TenantId, db: DbSession) -> JobOut:
        """Create a dubbed child job for a succeeded video job. Runs on the existing job/worker queue."""
        _require_storage()
        _check_channel(db, tenant_id, body.channel_id)
        parent = _owned_job(db, tenant_id, job_id)
        _require_files(parent)
        if parent.status != JobStatus.SUCCEEDED:
            raise HTTPException(status.HTTP_409_CONFLICT, "only succeeded jobs can be dubbed")

        s = get_settings()
        src = job_dir(s.data_dir, tenant_id, parent.id)
        if not (src / "output.mp4").is_file():
            raise HTTPException(status.HTTP_409_CONFLICT, "parent job has no output video to dub")
        if (src / "research.json").exists():
            raise _unprocessable("language", "this video was fact-checked in its own language, so it cannot be dubbed")

        cues, src_lang, _ = _job_cues(parent, src)
        source_lines = [clean_line(c.text) for c in cues]
        durations_ms = [c.duration_ms for c in cues]

        _admit_or_429(db, tenant_id)

        summary_payload: dict | None = None
        if body.captions is not None:
            if len(body.captions) != len(source_lines):
                raise _unprocessable(
                    "captions", f"this video has {len(source_lines)} captions, not {len(body.captions)}"
                )
            target_lines = body.captions
        elif body.language == src_lang:
            target_lines = source_lines
        else:
            saved_terms = load_glossary(s.data_dir, tenant_id, channel_id=body.channel_id)
            req_terms = [t.to_term() for t in (body.glossary or [])]
            merged_terms = merge_glossaries(saved_terms, req_terms)
            db.rollback()  # never hold a DB connection across model calls
            try:
                tr = translate_localized(
                    source_lines,
                    body.language,
                    s,
                    source_language=src_lang,
                    two_pass=body.two_pass,
                    summarize=body.summarize,
                    custom_terms=merged_terms,
                    style=body.translation_style,
                    durations_ms=durations_ms,
                    length_fit=True,
                )
                target_lines = tr.lines
                if tr.summary is not None:
                    summary_payload = tr.summary.to_dict()
            except NoTranslator as exc:
                raise _unprocessable("captions", "this server has no translation model; send your own lines") from exc
            except ProviderError as exc:
                log.warning("dub translation failed: %s", exc)
                raise HTTPException(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "the script could not be translated for dubbing right now; try again in a minute",
                ) from exc

        segments = [
            DubSegment(
                index=i,
                start_ms=cue.start_ms,
                end_ms=cue.start_ms + cue.duration_ms,
                source_text=src_line,
                target_text=tgt_line,
            )
            for i, (cue, src_line, tgt_line) in enumerate(zip(cues, source_lines, target_lines, strict=True))
        ]

        _admit_or_429(db, tenant_id)
        dub_options_meta = {
            "language": body.language,
            "caption_language": body.language,
            "voice": body.voice,
            "speed": body.speed,
            "min_speed": body.min_speed,
            "max_speed": body.max_speed,
            "preserve_background": body.preserve_background,
            "include_original_audio": body.include_original_audio,
            "voice_match": body.voice_match,
            "burn_subtitles": body.burn_subtitles,
        }
        child = Job(
            tenant_id=tenant_id,
            kind="dub",
            topic=parent.topic,
            template=parent.template,
            source_job_id=parent.id,
            source_upload_id=parent.source_upload_id,
            options=dub_options_meta,
        )
        db.add(child)
        db.flush()
        dst = job_dir(s.data_dir, tenant_id, child.id)
        dst.mkdir(parents=True, exist_ok=True)
        if (src / "timeline.json").is_file():
            _link_or_copy(src / "timeline.json", dst / "timeline.json")
        if summary_payload is not None:
            (dst / "glossary.json").write_text(
                json.dumps(summary_payload, indent=2, ensure_ascii=False), encoding="utf-8"
            )
        dub_req = {
            "parent_job_id": str(parent.id),
            "source_language": src_lang,
            "options": {
                **dub_options_meta,
                "consent_attestation": body.consent_attestation.model_dump() if body.consent_attestation else None,
            },
            "segments": [
                {
                    "index": seg.index,
                    "start_ms": seg.start_ms,
                    "end_ms": seg.end_ms,
                    "source_text": seg.source_text,
                    "target_text": seg.target_text,
                }
                for seg in segments
            ],
        }
        (dst / "dub_request.json").write_text(json.dumps(dub_req, indent=2, ensure_ascii=False), encoding="utf-8")
        db.commit()
        _enqueue_all(db, [child])
        audit(
            "job.dubbed",
            job_id=str(child.id),
            source_job_id=str(parent.id),
            language=body.language,
            voice_match=body.voice_match,
            voice_match_speaker=body.consent_attestation.speaker_name if body.consent_attestation else None,
        )
        db.refresh(child)
        return _out(child)

    return router
