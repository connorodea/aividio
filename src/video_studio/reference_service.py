"""Tenant-owned reference profiling jobs and their private analysis inputs."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import tempfile
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio.config import Settings
from video_studio.db import Job, JobStatus, Upload, UploadStatus, session_scope, utcnow
from video_studio.ingest import FAMILY_DEMUXERS, UploadRejected, is_audio, sniff, source_path
from video_studio.intel import profile, reference_download
from video_studio.intel.providers import tenant_intel_dir
from video_studio.intel_service import ResearchNotFound, ResearchUnavailable
from video_studio.render import RenderError
from video_studio.tenant_secrets import SecretError, open_, seal
from video_studio.timeline import REFERENCE_ANALYSIS_ONLY

log = logging.getLogger(__name__)
KIND = "reference_profile"
MAX_SECONDS = 3600
EVIDENCE_TTL_S = 24 * 3600
MAX_TRANSCRIPT_CHARS = 16_000
FRAME_COUNT = 4
FRAME_MAX_BYTES = 96 * 1024
MAX_ASR_SECONDS = 600
SOURCE_EVIDENCE = "source.json"
TranscriptText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_TRANSCRIPT_CHARS)]


class ProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    upload_id: UUID | None = Field(default=None, description="A ready video upload belonging to the user")
    media_url: str | None = Field(
        default=None,
        max_length=2048,
        repr=False,
        description="A public direct video URL or an enabled platform reference page supplied by the user",
    )
    transcript: TranscriptText | None = Field(default=None, description="Optional pasted transcript for measured WPM")
    chapters: list[dict[str, Any] | float | int] | None = Field(
        default=None,
        max_length=200,
        description="Optional chapter timestamps or {start_time, end_time, title} entries for chapter measurements",
    )
    scene_threshold: float | None = Field(
        default=None,
        gt=0.0,
        le=1.0,
        description="Optional ffmpeg scene-change detection threshold in (0, 1] (default 0.30)",
    )

    @field_validator("media_url")
    @classmethod
    def _media_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = value.strip()
        try:
            url = urlsplit(clean)
            host = (url.hostname or "").rstrip(".").lower().encode("idna").decode()
            _ = url.port
        except ValueError:
            raise ValueError("provide a direct HTTP(S) video file URL") from None
        if url.scheme not in ("https", "http") or not host or "@" in url.netloc or any(c.isspace() for c in clean):
            raise ValueError("provide a direct HTTP(S) video file URL without embedded credentials")
        return url._replace(fragment="").geturl()

    @model_validator(mode="after")
    def _one_source(self) -> ProfileRequest:
        if (self.upload_id is None) == (self.media_url is None):
            raise ValueError("provide exactly one of upload_id and media_url")
        return self


class ProfileSummary(BaseModel):
    id: UUID
    created_at: datetime
    media_ms: int
    wpm: float | None
    cuts_per_min: float


class ReferenceProfileOut(BaseModel):
    id: UUID
    provenance: str
    profile: profile.ReferenceProfile


def request_fingerprint(request: ProfileRequest) -> str:
    return hashlib.sha256(request.model_dump_json().encode()).hexdigest()


def _owned_upload(db: Session, tenant_id: UUID, upload_id: UUID, *, lock: bool = False) -> Upload:
    query = select(Upload).where(Upload.tenant_id == tenant_id, Upload.id == upload_id)
    upload = db.scalar(query.with_for_update() if lock else query)
    if upload is None:
        raise ResearchNotFound("Upload not found")
    return upload


class ProfileConflict(Exception):
    """A reference input is in the wrong state."""


def make_job(
    db: Session, settings: Settings, tenant_id: UUID, request: ProfileRequest, idempotency_key: str | None
) -> Job:
    if request.upload_id is not None:
        upload = _owned_upload(db, tenant_id, request.upload_id, lock=True)
        if upload.status != UploadStatus.READY:
            raise ProfileConflict("The upload is not ready")
        if is_audio(upload.filename):
            raise ProfileConflict("Reference profiling needs a video upload")
    options: dict[str, Any] = {
        "_request_fingerprint": request_fingerprint(request),
        "_transcript": request.transcript,
    }
    if request.chapters is not None:
        options["_chapters"] = request.chapters
    if request.scene_threshold is not None:
        options["_scene_threshold"] = request.scene_threshold
    if request.media_url:
        url = request.media_url
        if reference_download.is_platform_url(url):
            url = reference_download.validate_page(settings, url)
        try:
            options["_sealed_media_url"] = seal(settings.signing_secret, tenant_id, url)
        except SecretError:
            raise ResearchUnavailable("Direct reference media is not configured on this server") from None
    return Job(
        tenant_id=tenant_id,
        kind=KIND,
        topic="Reference video",
        source_upload_id=request.upload_id,
        idempotency_key=idempotency_key,
        options=options,
    )


def _upload_file(job: Job, settings: Settings) -> Path:
    with session_scope() as db:
        try:
            upload = _owned_upload(db, job.tenant_id, job.source_upload_id)
        except ResearchNotFound:
            raise RenderError("The uploaded reference is no longer available") from None
        if upload.status != UploadStatus.READY:
            raise RenderError("The uploaded reference is no longer available")
    source = source_path(settings.data_dir, job.tenant_id, job.source_upload_id)
    if not source.exists() and settings.storage_backend == "s3":
        from video_studio.objectstore import from_settings, upload_key

        source.parent.mkdir(parents=True, exist_ok=True)
        from_settings(settings).get_file(upload_key(job.tenant_id, job.source_upload_id), source)
    if not source.is_file():
        raise RenderError("The uploaded reference file is missing")
    return source


def _download(job: Job, settings: Settings, work: Path, checkpoint: Callable[[], None]) -> profile.FetchedProfileMedia:
    try:
        url = open_(settings.signing_secret, job.tenant_id, job.options["_sealed_media_url"])
        # Recheck stored requests at execution time, including when a queued job resumes.
        ProfileRequest(media_url=url)
    except (KeyError, ValueError, SecretError):
        raise RenderError("The stored reference media URL is unavailable or invalid") from None
    if reference_download.is_platform_url(url):
        return reference_download.YtDlpReferenceMediaProvider(
            tenant_id=job.tenant_id, settings=settings, checkpoint=checkpoint
        ).fetch_profile_media(url, work)
    return profile.HttpProfileMediaProvider(
        tenant_id=job.tenant_id, allow_network=True, public_only=True, checkpoint=checkpoint
    ).fetch_profile_media(url, work)


def _transcribe(
    settings: Settings, source: Path, work: Path, seconds: float, demuxer: str, checkpoint: Callable[[], None]
) -> str | None:
    from video_studio.caption_pipeline import _run_limited, transcribe_timeout_s, whisper_transcriber
    from video_studio.voiceover import asr_available

    if not asr_available():
        return None
    wav = work / "speech.wav"
    profile._run_media_cmd(
        "ffmpeg",
        [
            "-v",
            "error",
            "-nostdin",
            "-protocol_whitelist",
            "file",
            "-f",
            demuxer,
            "-i",
            str(source),
            "-t",
            str(seconds),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            str(wav),
        ],
        timeout_s=profile.DEFAULT_FFMPEG_TIMEOUT_S,
        checkpoint=checkpoint,
    )
    limit = min(MAX_ASR_SECONDS, transcribe_timeout_s(round(seconds * 1000)))
    transcriber = whisper_transcriber(settings, deadline=time.monotonic() + limit)
    try:
        words, _ = _run_limited(
            lambda: transcriber(wav, None, True), limit, "Reference speech recognition timed out", checkpoint=checkpoint
        )
    except Exception as exc:
        from video_studio.pipeline import Cancelled

        if isinstance(exc, Cancelled):
            raise
        log.info("Reference speech recognition unavailable (%s)", type(exc).__name__)
        return None
    return " ".join(word.text for word in words) or None


def _frames(source: Path, work: Path, seconds: float, demuxer: str, checkpoint: Callable[[], None]) -> list[dict]:
    frames = []
    for index in range(FRAME_COUNT):
        at = round(seconds * (index + 0.5) / FRAME_COUNT, 3)
        image = work / "sample.jpg"
        profile._run_media_cmd(
            "ffmpeg",
            [
                "-v",
                "error",
                "-nostdin",
                "-y",
                "-protocol_whitelist",
                "file",
                "-f",
                demuxer,
                "-ss",
                str(at),
                "-i",
                str(source),
                "-map",
                "0:V:0",
                "-frames:v",
                "1",
                "-vf",
                "scale=384:384:force_original_aspect_ratio=decrease",
                "-q:v",
                "5",
                "-threads",
                "1",
                str(image),
            ],
            timeout_s=30,
            checkpoint=checkpoint,
        )
        if image.is_file():
            if 0 < image.stat().st_size <= FRAME_MAX_BYTES:
                frames.append({"at_s": at, "jpeg_base64": base64.b64encode(image.read_bytes()).decode("ascii")})
            image.unlink()
    return frames


def _measure(
    job: Job, settings: Settings, work: Path, stage: Callable[[str, float], None], checkpoint: Callable[[], None]
) -> tuple[profile.ReferenceProfile, dict]:
    stage("read", 0.05)
    if job.source_upload_id:
        fetched = profile.FetchedProfileMedia(_upload_file(job, settings))
    else:
        fetched = _download(job, settings, work, checkpoint)
    source = fetched.video_path
    try:
        demuxer = FAMILY_DEMUXERS[sniff(source)]
    except UploadRejected as exc:
        raise RenderError(str(exc)) from None
    stage("measure", 0.2)
    options = job.options or {}
    threshold = float(options.get("_scene_threshold") or profile.DEFAULT_SCENE_THRESHOLD)
    try:
        stream = profile.probe_video_stream(source, demuxer=demuxer, checkpoint=checkpoint)
        max_seconds = settings.reference_max_seconds if fetched.source else MAX_SECONDS
        if not math.isfinite(stream.duration_s) or not 0 < stream.duration_s <= max_seconds:
            raise RenderError(f"Reference videos must be no longer than {max_seconds} seconds")
        if fetched.source and stream.height > 480:
            raise RenderError("Downloaded reference video exceeds the 480p limit")
        if max(stream.width, stream.height) > 4096 or not math.isfinite(stream.fps):
            raise RenderError("Reference video geometry is outside supported bounds")
        cuts = profile.detect_hard_cuts(
            source,
            scene_threshold=threshold,
            demuxer=demuxer,
            max_seconds=stream.duration_s,
            checkpoint=checkpoint,
        )
    except profile.ProfileMediaError:
        raise RenderError("The reference video could not be measured with ffmpeg or ffprobe") from None
    transcript = options.get("_transcript") or fetched.captions_text
    if not transcript and stream.has_audio:
        stage("transcribe", 0.55)
        try:
            transcript = _transcribe(settings, source, work, stream.duration_s, demuxer, checkpoint)
        except profile.ProfileMediaError:
            log.info("Reference audio could not be extracted")
    stage("sample", 0.8)
    try:
        frames = _frames(source, work, stream.duration_s, demuxer, checkpoint)
    except profile.ProfileMediaError:
        log.info("Reference frames could not be sampled")
        frames = []
    raw_chapters = options.get("_chapters")
    chapters = raw_chapters if raw_chapters is not None else (fetched.chapters or stream.chapters or None)
    try:
        measured = profile.assemble_profile(
            duration_s=stream.duration_s,
            width=stream.width,
            height=stream.height,
            fps=stream.fps,
            cut_times_s=cuts,
            scene_threshold=threshold,
            captions_text=transcript,
            chapters=chapters,
            provenance=REFERENCE_ANALYSIS_ONLY,
        )
    except ValueError as exc:
        raise RenderError(f"Invalid reference profile inputs: {exc}") from None
    return measured, {
        "provenance": REFERENCE_ANALYSIS_ONLY,
        "transcript": (transcript or "")[:MAX_TRANSCRIPT_CHARS],
        "frames": frames,
        **({"source": fetched.source} if fetched.source else {}),
    }


def measure_job(
    job: Job, settings: Settings, stage: Callable[[str, float], None], checkpoint: Callable[[], None]
) -> tuple[profile.ReferenceProfile, dict]:
    root = tenant_intel_dir(settings.data_dir, job.tenant_id, "reference-work")
    root.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f"{job.id}-", dir=root))
    analysis_ok = False
    try:
        result = _measure(job, settings, work, stage, checkpoint)
        analysis_ok = True
        return result
    finally:
        reference_download.cleanup_work(work, analysis_ok=analysis_ok)


def persist(job: Job, settings: Settings, measured: profile.ReferenceProfile, evidence: dict) -> dict:
    path = profile.profile_path(settings.data_dir, job.tenant_id, str(job.id))
    if source := evidence.get("source"):
        # Serialize publication of derived evidence with takedown edits.
        with reference_download.blocklist(settings) as entries:
            reference_download.check_blocklist(entries, source)
            if evidence["frames"]:
                profile.write_json(path.with_name("frames.json"), {"frames": evidence["frames"]})
            else:
                discard_samples(settings, job.tenant_id, job.id)
            profile.write_json(path, measured.to_dict())
            profile.write_json(path.with_name(SOURCE_EVIDENCE), {k: v for k, v in evidence.items() if k != "frames"})
    else:
        profile.write_json(path, measured.to_dict())
        profile.write_json(path.with_name("analysis.json"), evidence)
    return {
        "kind": KIND,
        "profile_id": str(job.id),
        "media_ms": round(measured.duration_s * 1000),
        "wpm": measured.wpm,
        "cuts_per_min": measured.cuts_per_min,
        "provenance": REFERENCE_ANALYSIS_ONLY,
    }


def _succeeded(db: Session, tenant_id: UUID):
    return select(Job).where(
        Job.tenant_id == tenant_id, Job.kind == KIND, Job.status == JobStatus.SUCCEEDED, Job.purged_at.is_(None)
    )


def get_profile(
    db: Session, settings: Settings, tenant_id: UUID, profile_id: UUID, *, lock: bool = False
) -> ReferenceProfileOut:
    query = _succeeded(db, tenant_id).where(Job.id == profile_id)
    if db.scalar(query.with_for_update() if lock else query) is None:
        raise ResearchNotFound("Reference profile not found")
    result = profile.load_profile(settings.data_dir, tenant_id, str(profile_id))
    if result is None:
        raise ResearchUnavailable("Reference profile storage is unavailable")
    return ReferenceProfileOut(id=profile_id, provenance=REFERENCE_ANALYSIS_ONLY, profile=result)


def list_profiles(db: Session, tenant_id: UUID, limit: int) -> list[ProfileSummary]:
    jobs = db.scalars(_succeeded(db, tenant_id).order_by(Job.created_at.desc(), Job.id.desc()).limit(limit))
    return [ProfileSummary(id=job.id, created_at=job.created_at, **job.result) for job in jobs]


def delete_profile(db: Session, settings: Settings, tenant_id: UUID, profile_id: UUID) -> None:
    job = db.scalar(_succeeded(db, tenant_id).where(Job.id == profile_id).with_for_update())
    if job is None:
        raise ResearchNotFound("Reference profile not found")
    job.purged_at = utcnow()
    job.result = None
    db.commit()
    purge(settings, tenant_id, profile_id)


def _evidence_path(settings: Settings, tenant_id: UUID, profile_id: UUID) -> Path:
    return profile.profile_path(settings.data_dir, tenant_id, str(profile_id)).with_name("analysis.json")


def read_evidence(settings: Settings, tenant_id: UUID, profile_id: UUID) -> dict:
    path = _evidence_path(settings, tenant_id, profile_id)
    try:
        try:
            evidence = json.loads(path.with_name(SOURCE_EVIDENCE).read_bytes())
        except FileNotFoundError:
            if path.stat().st_mtime < time.time() - EVIDENCE_TTL_S:
                return {}
            return json.loads(path.read_bytes())
        samples = path.with_name("frames.json")
        try:
            if samples.stat().st_mtime >= time.time() - EVIDENCE_TTL_S:
                evidence.update(json.loads(samples.read_text(encoding="utf-8")))
        except FileNotFoundError:
            pass
        return evidence
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise ResearchUnavailable("Reference analysis storage is unavailable") from None


def purge(settings: Settings, tenant_id: UUID, profile_id: UUID) -> None:
    folder = profile.profile_path(settings.data_dir, tenant_id, str(profile_id)).parent
    # Keep source metadata available for a takedown retry until all other files are gone.
    for name in ("frames.json", "profile.json", "format.json", "analysis.json", SOURCE_EVIDENCE):
        (folder / name).unlink(missing_ok=True)


def discard_samples(settings: Settings, tenant_id: UUID, profile_id: UUID) -> None:
    _evidence_path(settings, tenant_id, profile_id).with_name("frames.json").unlink(missing_ok=True)


def purge_blocked(settings: Settings, entry: str) -> int:
    """Delete measured and format profiles matched by an operator's takedown request."""
    removed = 0
    for path in (settings.data_dir / "tenants").glob(f"*/intel/profiles/*/{SOURCE_EVIDENCE}"):
        try:
            tenant_id = UUID(path.parents[3].name)
            job_id = UUID(path.parent.name)
        except ValueError:
            continue
        with session_scope() as db:
            job = db.scalar(
                select(Job).where(Job.id == job_id, Job.tenant_id == tenant_id, Job.kind == KIND).with_for_update()
            )
            try:
                source = json.loads(path.read_bytes()).get("source")
            except FileNotFoundError:
                continue
            if not source or not reference_download.matches_blocklist({entry}, source):
                continue
            if job is not None:
                job.purged_at = job.purged_at or utcnow()
                job.result = None
        purge(settings, tenant_id, job_id)
        removed += 1
    return removed


def sweep(settings: Settings) -> int:
    """Clean private analysis evidence and scratch left behind by dead workers."""
    cutoff = time.time() - EVIDENCE_TTL_S
    root = settings.data_dir / "tenants"
    paths = [
        *root.glob("*/intel/reference-work/*"),
        *root.glob("*/intel/profiles/*/analysis.json"),
        *root.glob("*/intel/profiles/*/.analysis.json.*"),
        *root.glob("*/intel/profiles/*/frames.json"),
        *root.glob("*/intel/profiles/*/.frames.json.*"),
        *root.glob(f"*/intel/profiles/*/.{SOURCE_EVIDENCE}.*"),
    ]
    removed = 0
    for path in paths:
        try:
            if path.is_symlink() or path.stat().st_mtime >= cutoff:
                continue
            if path.is_dir():
                reference_download.cleanup_work(path, abandoned=True)
            else:
                path.unlink()
            removed += 1
        except FileNotFoundError:
            continue
    return removed
