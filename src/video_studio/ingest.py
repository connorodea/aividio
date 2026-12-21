"""Uploaded source videos: where they live, and how an untrusted file is checked before anything decodes it.

Layout: <data_dir>/tenants/<tenant_id>/uploads/<upload_id>/source  (one file, no user-chosen name on disk).
An upload is received in chunks into `source.part`, then `finalize` checks it in three steps:
  1. magic bytes say MP4/MOV (ISO BMFF) or Matroska/WebM;
  2. ffprobe, under the renderer's CPU limit and timeout, reading only the local file (protocol whitelist `file`);
  3. the probe result must have a video stream in an allowed codec, an audio stream, sane dimensions, a
     duration within the tenant plan's cap, and a video track as long as that duration (the audio may be shorter).
Composition imports can retain a video without an audio stream.
Only then is the file renamed to `source` and marked ready.

A voiceover (VS-11-004) is an audio upload: the file name ends in .wav, .mp3, .m4a or .flac, and the same three steps
check for a WAV/MP3/M4A container with an audio track in an allowed codec and no video track.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import uuid
from dataclasses import asdict, dataclass
from datetime import timedelta
from pathlib import Path

from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.raster_asset import MAX_IMAGE_SOURCE_BYTES, decode_image

# Demuxers we accept, as ffprobe names them, mapped to the format forced when ffmpeg reads the file later.
CONTAINERS = {"mov,mp4,m4a,3gp,3g2,mj2": "mov", "matroska,webm": "matroska"}
# Demuxer ffprobe is forced to use for each family sniff() recognises, so it never guesses from the content.
FAMILY_DEMUXERS = {"isobmff": "mov", "matroska": "matroska"}
# Video codecs we accept (ffprobe name -> name shown to the user). VIDEO_CODECS is derived so the two never drift.
VIDEO_CODEC_LABELS = {
    "h264": "H.264",
    "hevc": "HEVC",
    "vp8": "VP8",
    "vp9": "VP9",
    "av1": "AV1",
    "mpeg4": "MPEG-4",
    "prores": "ProRes",
}
VIDEO_CODECS = frozenset(VIDEO_CODEC_LABELS)
*_first, _last = VIDEO_CODEC_LABELS.values()
VIDEO_CODEC_HINT = f"{', '.join(_first)} or {_last}"  # "H.264, HEVC, ... or ProRes"
VIDEO_EXTENSIONS = frozenset({".mp4", ".mov", ".m4v", ".webm", ".mkv"})
AUDIO_EXTENSIONS = frozenset({".wav", ".mp3", ".m4a", ".flac"})
IMAGE_EXTENSIONS = {".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg"}
PDF_EXTENSIONS = frozenset({".pdf"})
EXTENSIONS = VIDEO_EXTENSIONS | AUDIO_EXTENSIONS
MAX_PDF_BYTES = 25 * 1024 * 1024
MAX_PDF_PAGES = 50
# Voiceover audio: demuxers ffprobe reports -> the format forced when ffmpeg reads the file later.
AUDIO_CONTAINERS = {"flac": "flac", "wav": "wav", "mp3": "mp3", "mov,mp4,m4a,3gp,3g2,mj2": "mov"}
AUDIO_FAMILY_DEMUXERS = {"flac": "flac", "wav": "wav", "mp3": "mp3", "isobmff": "mov"}
AUDIO_CODECS = frozenset({"pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_f32le", "pcm_u8", "mp3", "aac", "alac", "flac"})
# A voiceover file is at most this big whatever the plan allows for videos (a 10-minute 48 kHz stereo WAV is 110 MB).
# Stills (stock and AI images): family sniff_image() recognises -> the single-image demuxer forced when ffmpeg reads it.
IMAGE_DEMUXERS = {"png": "png_pipe", "jpeg": "jpeg_pipe", "webp": "webp_pipe"}
MAX_AUDIO_BYTES = 150 * 1024 * 1024
MAX_DIMENSION = 4096
CHUNK_SIZE = 4 * 1024 * 1024  # below the dashboard proxy's 10 MB request-body limit
PROBE_TIMEOUT_S = 30
# A video track may end this much before or after the length the file states (encoders round the last frame).
DURATION_TOLERANCE_MS, DURATION_TOLERANCE_SHARE = 1500, 0.10


class UploadRejected(ValueError):
    """The file is not a video we accept. The message is safe to show the user."""


def upload_dir(data_dir: Path, tenant_id: uuid.UUID, upload_id: uuid.UUID) -> Path:
    return data_dir / "tenants" / str(tenant_id) / "uploads" / str(upload_id)


def part_path(data_dir: Path, tenant_id: uuid.UUID, upload_id: uuid.UUID) -> Path:
    return upload_dir(data_dir, tenant_id, upload_id) / "source.part"


def source_path(data_dir: Path, tenant_id: uuid.UUID, upload_id: uuid.UUID) -> Path:
    return upload_dir(data_dir, tenant_id, upload_id) / "source"


def clean_filename(name: str) -> str:
    """Display name only (never a path on disk): last path component, printable, at most 200 characters."""
    base = re.split(r"[\\/]", name)[-1]
    base = re.sub(r"[\x00-\x1f\x7f]", "", base).strip()
    return base[:200] or "video"


def is_audio(name: str) -> bool:
    """An upload is a voiceover when its file name ends in an audio extension."""
    return Path(clean_filename(name)).suffix.lower() in AUDIO_EXTENSIONS


def is_pdf(name: str) -> bool:
    """An upload is a PDF document when its file name ends in .pdf."""
    return Path(clean_filename(name)).suffix.lower() in PDF_EXTENSIONS


def upload_kind(name: str) -> str:
    suffix = Path(clean_filename(name)).suffix.lower()
    if suffix in PDF_EXTENSIONS:
        return "pdf"
    if suffix in IMAGE_EXTENSIONS:
        return "image"
    return "audio" if suffix in AUDIO_EXTENSIONS else "video"


def check_extension(name: str, *, allow_images: bool = False, allow_pdfs: bool = False) -> None:
    suffix = Path(clean_filename(name)).suffix.lower()
    if allow_images and suffix in IMAGE_EXTENSIONS:
        return
    if allow_pdfs and suffix in PDF_EXTENSIONS:
        return
    if suffix not in EXTENSIONS:
        # The suffix is the caller's text, so the message lists what is accepted and does not repeat it.
        extra: list[str] = []
        if allow_images:
            extra.append("a PNG/JPEG image")
        if allow_pdfs:
            extra.append("a PDF (.pdf)")
        tail = f", {', '.join(extra)}" if extra else ""
        raise UploadRejected(
            f"unsupported file type; upload a video ({', '.join(sorted(VIDEO_EXTENSIONS))}) "
            f"or a voiceover ({', '.join(sorted(AUDIO_EXTENSIONS))}){tail}"
        )


def append_chunk(path: Path, offset: int, data: bytes) -> int:
    """Write `data` at `offset`; the caller has already checked offset == bytes received. Returns the new size."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("r+b" if path.exists() else "wb") as f:
        f.seek(offset)
        f.write(data)
        f.truncate()
        return f.tell()


def sniff(path: Path) -> str:
    """Container family from magic bytes: 'isobmff' or 'matroska'. Raises UploadRejected otherwise."""
    with path.open("rb") as f:
        head = f.read(16)
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return "isobmff"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "matroska"
    raise UploadRejected("this file is not an MP4, MOV, WebM or MKV video")


def sniff_audio(path: Path) -> str:
    """Audio family from magic bytes: 'flac', 'wav', 'mp3' or 'isobmff' (M4A). Raises UploadRejected otherwise."""
    with path.open("rb") as f:
        head = f.read(16)
    if head.startswith(b"fLaC"):
        return "flac"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    if head[:3] == b"ID3" or (len(head) >= 2 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0):
        return "mp3"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return "isobmff"
    raise UploadRejected("this file is not a WAV, MP3, M4A or native FLAC audio file")


def sniff_image(path: Path) -> str:
    """Still-image family from magic bytes: 'png', 'jpeg' or 'webp'. Raises UploadRejected otherwise."""
    with path.open("rb") as f:
        head = f.read(16)
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if head[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    raise UploadRejected("this file is not a PNG, JPEG or WebP image")


def ffprobe(path: Path, timeout: int = PROBE_TIMEOUT_S, demuxer: str | None = None) -> dict:
    """ffprobe JSON for a local untrusted file: no network/protocol access, CPU-capped, time-boxed, and read with
    `demuxer` (from sniff via FAMILY_DEMUXERS) instead of letting ffprobe probe for one."""
    exe = shutil.which("ffprobe")
    if not exe:
        raise RuntimeError("ffprobe is not installed")
    cmd = [
        exe,
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-probesize",
        "50M",
        "-analyzeduration",
        "20M",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        *(["-f", demuxer] if demuxer else []),
        str(path),
    ]
    try:
        proc = run_bounded(cmd, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise UploadRejected("the video could not be read in time") from exc
    except OutputLimitExceeded as exc:
        raise UploadRejected("the video could not be read") from exc
    if proc.returncode != 0:
        raise UploadRejected("the video could not be read; it may be damaged or in an unsupported format")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise UploadRejected("the video could not be read") from exc


@dataclass(frozen=True)
class MediaInfo:
    container: str  # demuxer to force when reading: 'mov' or 'matroska'
    duration_ms: int
    width: int
    height: int
    fps: float
    video_codec: str
    audio_codec: str | None
    rotation: int = 0

    def to_json(self) -> dict:
        return asdict(self)


def _fps(stream: dict) -> float:
    for key in ("avg_frame_rate", "r_frame_rate"):
        num, _, den = str(stream.get(key, "0/1")).partition("/")
        try:
            value = float(num) / float(den or 1)
        except (ValueError, ZeroDivisionError):
            continue
        if 1 <= value <= 240:
            return round(value, 3)
    return 30.0


def _rotation(stream: dict) -> int:
    for side in stream.get("side_data_list", []) or []:
        if "rotation" in side:
            return int(round(float(side["rotation"]))) % 360
    tag = (stream.get("tags") or {}).get("rotate")
    return int(tag) % 360 if tag and str(tag).lstrip("-").isdigit() else 0


def durations_agree(a_ms: int, b_ms: int) -> bool:
    return abs(a_ms - b_ms) <= max(DURATION_TOLERANCE_MS, max(a_ms, b_ms) * DURATION_TOLERANCE_SHARE)


def stream_duration_ms(stream: dict) -> int | None:
    """A stream's own length: `duration` (MP4/MOV) or the DURATION tag (Matroska writes HH:MM:SS.fffffffff)."""
    try:
        if stream.get("duration") not in (None, "", "N/A"):
            return round(float(stream["duration"]) * 1000)
        tags = {k.upper(): v for k, v in (stream.get("tags") or {}).items()}
        h, m, sec = str(tags["DURATION"]).split(":")
        return round((int(h) * 3600 + int(m) * 60 + float(sec)) * 1000)
    except (KeyError, TypeError, ValueError):
        return None


def validate_probe(info: dict, max_duration_s: int, family: str, *, require_audio: bool = True) -> MediaInfo:
    """Apply the acceptance rules to an ffprobe result. Raises UploadRejected with a user-facing reason."""
    fmt = info.get("format") or {}
    container = CONTAINERS.get(fmt.get("format_name", ""))
    if container is None:
        raise UploadRejected("unsupported container; upload MP4, MOV, WebM or MKV")
    if (container == "mov") != (family == "isobmff"):
        raise UploadRejected("the file's contents do not match its container")
    streams = info.get("streams") or []
    video = [
        s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")
    ]
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    if not video:
        raise UploadRejected("no video track found")
    if require_audio and not audio:
        raise UploadRejected("the video has no audio track, so there is nothing to caption")
    v = video[0]
    if v.get("codec_name") not in VIDEO_CODECS:
        raise UploadRejected(f"unsupported video codec {v.get('codec_name')}; use {VIDEO_CODEC_HINT}")
    width, height = int(v.get("width") or 0), int(v.get("height") or 0)
    if not (16 <= width <= MAX_DIMENSION and 16 <= height <= MAX_DIMENSION):
        raise UploadRejected(f"video size {width}x{height} is outside 16-{MAX_DIMENSION} pixels")
    try:
        duration_ms = round(float(fmt.get("duration") or v.get("duration")) * 1000)
    except (TypeError, ValueError) as exc:
        raise UploadRejected("the video has no readable duration") from exc
    if duration_ms < 1000:
        raise UploadRejected("the video is shorter than one second")
    if duration_ms > max_duration_s * 1000:
        raise UploadRejected(
            f"the video is {duration_ms / 1000:.0f} s long; your plan allows up to {max_duration_s} s per upload"
        )
    # An audio track that ends early is normal (it is padded with silence later); a video track that does not
    # match the stated length means the header does not describe the streams.
    video_ms = stream_duration_ms(v)
    if video_ms is not None and not durations_agree(video_ms, duration_ms):
        raise UploadRejected(
            f"the file says it is {duration_ms / 1000:.1f} s long but its video track lasts {video_ms / 1000:.1f} s; "
            "the file may be damaged or mislabelled, so re-export it and upload it again"
        )
    rotation = _rotation(v)
    if rotation in (90, 270):
        width, height = height, width
    audio_codec = audio[0].get("codec_name", "") if audio else None
    return MediaInfo(container, duration_ms, width, height, _fps(v), v["codec_name"], audio_codec, rotation)


@dataclass(frozen=True)
class AudioInfo:
    container: str  # demuxer to force when reading: 'wav', 'mp3', 'mov' or 'flac'
    duration_ms: int
    audio_codec: str
    sample_rate: int
    channels: int

    def to_json(self) -> dict:
        return asdict(self)


def check_native_flac(container: str, streams: list[dict], codec: str) -> None:
    """Admit one native FLAC track, optionally carrying attached artwork."""
    if container != "flac" and codec != "flac":
        return
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    if container != "flac" or codec != "flac" or len(audio) != 1:
        raise UploadRejected("a native FLAC source must contain exactly one FLAC audio stream")
    for stream in streams:
        if stream.get("codec_type") == "audio":
            continue
        if stream.get("codec_type") != "video" or not (stream.get("disposition") or {}).get("attached_pic"):
            raise UploadRejected("a native FLAC source may contain only audio and attached artwork")


def validate_audio_probe(
    info: dict, max_duration_s: int, family: str, *, require_single_aac: bool = False
) -> AudioInfo:
    """Check voiceover container, streams, duration, sample rate and channel count."""
    fmt = info.get("format") or {}
    container = AUDIO_CONTAINERS.get(fmt.get("format_name", ""))
    if container is None:
        raise UploadRejected("unsupported audio container; upload WAV, MP3, M4A or native FLAC")
    if AUDIO_FAMILY_DEMUXERS[family] != container:
        raise UploadRejected("the file's contents do not match its container")
    streams = info.get("streams") or []
    if any(s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic") for s in streams):
        raise UploadRejected("this audio file has a video track; upload the video itself, or audio only")
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    if not audio:
        raise UploadRejected("no audio track found")
    a = audio[0]
    check_native_flac(container, streams, a.get("codec_name", ""))
    if require_single_aac and (family != "isobmff" or len(audio) != 1 or a.get("codec_name") != "aac"):
        raise UploadRejected("a partner M4A source must contain exactly one AAC audio track")
    if a.get("codec_name") not in AUDIO_CODECS:
        raise UploadRejected(f"unsupported audio codec {a.get('codec_name')}; use PCM WAV, MP3, AAC or native FLAC")
    try:
        duration_ms = round(float(fmt.get("duration") or a.get("duration")) * 1000)
    except (TypeError, ValueError) as exc:
        raise UploadRejected("the audio has no readable duration") from exc
    if duration_ms < 1000:
        raise UploadRejected("the audio is shorter than one second")
    if duration_ms > max_duration_s * 1000:
        raise UploadRejected(
            f"the audio is {duration_ms / 1000:.0f} s long; your plan allows voiceovers up to {max_duration_s} s"
        )
    try:
        rate, channels = int(a.get("sample_rate") or 0), int(a.get("channels") or 0)
    except ValueError as exc:
        raise UploadRejected("the audio track could not be read") from exc
    if not (8000 <= rate <= 192000 and 1 <= channels <= 8):
        raise UploadRejected("the audio track has an unsupported sample rate or channel count")
    return AudioInfo(container, duration_ms, a["codec_name"], rate, channels)


@dataclass(frozen=True)
class ImageInfo:
    container: str
    width: int
    height: int
    duration_ms: None = None


def inspect_upload_image(path: Path, filename: str) -> ImageInfo:
    family = sniff_image(path)
    expected = IMAGE_EXTENSIONS.get(Path(clean_filename(filename)).suffix.lower())
    if family != expected:
        raise UploadRejected("image type differs from its file extension")
    with path.open("rb") as source:
        data = source.read(MAX_IMAGE_SOURCE_BYTES + 1)
    try:
        with decode_image(data) as image:
            return ImageInfo(family, image.width, image.height)
    except ValueError as exc:
        raise UploadRejected("image requires a bounded single-frame PNG or JPEG") from exc


@dataclass(frozen=True)
class PdfInfo:
    container: str = "pdf"
    page_count: int = 0
    duration_ms: None = None


def inspect_upload_pdf(path: Path) -> PdfInfo:
    from video_studio.source_inputs import SourceInputValidationError, validate_pdf_upload

    try:
        pages = validate_pdf_upload(path, max_pdf_bytes=MAX_PDF_BYTES, max_pages=MAX_PDF_PAGES)
    except SourceInputValidationError as exc:
        raise UploadRejected(str(exc)) from exc
    return PdfInfo(container="pdf", page_count=pages)


def finalize(
    part: Path,
    dest: Path,
    max_duration_s: int,
    audio: bool = False,
    *,
    image_filename: str | None = None,
    pdf: bool = False,
    require_audio: bool = True,
    require_single_aac: bool = False,
    audio_filename: str | None = None,
) -> tuple[MediaInfo | AudioInfo | ImageInfo | PdfInfo, str]:
    """Check a complete video, voiceover, still image or PDF document and move it into place.
    Returns its media info and sha256.

    On rejection the partial file is deleted and UploadRejected is raised.
    """
    import hashlib

    try:
        if pdf:
            media = inspect_upload_pdf(part)
        elif image_filename is not None:
            media = inspect_upload_image(part, image_filename)
        elif audio:
            family = sniff_audio(part)
            if audio_filename is not None and (Path(audio_filename).suffix.lower() == ".flac") != (family == "flac"):
                raise UploadRejected("the .flac filename and native FLAC container must match")
            media = validate_audio_probe(
                ffprobe(part, demuxer=AUDIO_FAMILY_DEMUXERS[family]),
                max_duration_s,
                family,
                require_single_aac=require_single_aac,
            )
        else:
            family = sniff(part)
            media = validate_probe(
                ffprobe(part, demuxer=FAMILY_DEMUXERS[family]), max_duration_s, family, require_audio=require_audio
            )
    except UploadRejected:
        part.unlink(missing_ok=True)
        raise
    h = hashlib.sha256()
    with part.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    part.replace(dest)
    return media, h.hexdigest()


# A completion check (probe <= 30 s, hashing and an S3 copy of at most a few GB) never takes this long.
STALE_CHECK = timedelta(hours=1)


def restore_part(data_dir: Path, tenant_id: uuid.UUID, upload_id: uuid.UUID) -> None:
    """Undo finalize's rename after an interrupted check, so the upload can be completed again."""
    part, source = part_path(data_dir, tenant_id, upload_id), source_path(data_dir, tenant_id, upload_id)
    if source.exists() and not part.exists():
        source.replace(part)


def uses_upload(upload_id):
    """SQL condition: a job using this upload as video, narration or a creative audio cue.

    `upload_id` is a UUID, or a column such as Upload.id for a correlated subquery."""
    from sqlalchemy import String, and_, cast, func, or_
    from sqlalchemy.dialects.postgresql import JSONB

    from video_studio.db import Job
    from video_studio.usage import CREATIVE_RENDER_KIND

    ref = str(upload_id) if isinstance(upload_id, uuid.UUID) else cast(upload_id, String)
    creative_cues = cast(Job.options["audio"], JSONB)
    return or_(
        Job.source_upload_id == upload_id,
        and_(
            Job.kind == "studio_render",
            Job.options["named_composition_id"].as_string().is_not(None),
            func.jsonb_exists(cast(Job.options["_source_pins"], JSONB), cast(ref, String)),
        ),
        Job.options["voiceover_upload_id"].as_string() == ref,
        Job.options["source"]["upload_id"].as_string() == ref,
        and_(
            Job.kind == CREATIVE_RENDER_KIND,
            creative_cues.contains(
                func.jsonb_build_array(func.jsonb_build_object(cast("asset_id", String), cast(ref, String)))
            ),
        ),
    )


def mixed_import_holds_upload(tenant_id, upload_id):
    """Pending originals are owned by the import through publication or confirmed removal."""
    from sqlalchemy import String, cast, exists, or_
    from sqlalchemy.dialects.postgresql import JSONB

    from video_studio.db import Job

    return exists().where(
        Job.tenant_id == tenant_id,
        Job.kind == "studio_import",
        Job.options["_direct_artifact"].as_string().is_not(None),
        Job.options["_composition_digest"].as_string().is_not(None),
        or_(
            Job.source_upload_id == upload_id,
            cast(Job.options["_composition_staged"], JSONB).has_key(cast(upload_id, String)),
        ),
    )


def expire_uploads(db, settings, tenant_id: uuid.UUID | None = None) -> int:
    """Delete abandoned uploads (all tenants, or one): unfinished past PENDING_UPLOAD_TTL, or ready past
    READY_UPLOAD_TTL with no live project or active job using them. A completion check that died is returned to
    pending after STALE_CHECK so the client can complete again. Locked rows are skipped (a request is using them;
    the next sweep retries). Returns how many uploads were deleted; the caller commits."""
    from itertools import batched

    from sqlalchemy import and_, exists, func, or_, select

    from video_studio.db import Job, JobStatus, StudioProject, StudioProjectSource, Upload, UploadStatus, utcnow
    from video_studio.quotas import PENDING_UPLOAD_TTL, READY_UPLOAD_TTL

    now = utcnow()
    active_states = (JobStatus.QUEUED, JobStatus.RUNNING)
    active_job = exists().where(
        Job.tenant_id == Upload.tenant_id, uses_upload(Upload.id), Job.status.in_(active_states)
    )
    live_project = (StudioProject.tenant_id == Upload.tenant_id, StudioProject.deleted_at.is_(None))
    primary_source = exists().where(*live_project, StudioProject.upload_id == Upload.id)
    pending = (
        exists()
        .where(
            Job.id == StudioProjectSource.pending_job_id,
            Job.tenant_id == Upload.tenant_id,
            Job.cancel_requested.is_(False),
            or_(
                and_(Job.status == JobStatus.QUEUED, Job.created_at >= now - READY_UPLOAD_TTL),
                and_(
                    Job.status == JobStatus.RUNNING,
                    func.coalesce(Job.heartbeat_at, Job.started_at, Job.created_at) >= now - READY_UPLOAD_TTL,
                ),
            ),
        )
        .correlate(Upload, StudioProjectSource)
    )
    named_source = exists().where(
        *live_project,
        StudioProject.id == StudioProjectSource.project_id,
        StudioProjectSource.upload_id == Upload.id,
        or_(StudioProjectSource.pending_job_id.is_(None), pending),
    )
    in_use = or_(active_job, primary_source, named_source)
    q = select(Upload).where(
        or_(
            and_(
                Upload.status == UploadStatus.PENDING,
                Upload.created_at < now - PENDING_UPLOAD_TTL,
                ~mixed_import_holds_upload(Upload.tenant_id, Upload.id),
            ),
            and_(Upload.status == UploadStatus.READY, Upload.completed_at < now - READY_UPLOAD_TTL, ~in_use),
        )
    )
    stuck = select(Upload).where(Upload.status == UploadStatus.COMPLETING, Upload.check_started_at < now - STALE_CHECK)
    if tenant_id is not None:
        q, stuck = q.where(Upload.tenant_id == tenant_id), stuck.where(Upload.tenant_id == tenant_id)
    for upload in db.execute(stuck.with_for_update(skip_locked=True)).scalars():
        restore_part(settings.data_dir, upload.tenant_id, upload.id)
        upload.status, upload.check_started_at = UploadStatus.PENDING, None
    # Admission locks each input before recording project ownership. Recheck using a fresh statement snapshot
    # after taking the locks: ownership can commit after the first SELECT starts and before it reaches that row.
    ids = db.scalars(q.with_only_columns(Upload.id).with_for_update(skip_locked=True, of=Upload)).all()
    expired = [row for batch in batched(ids, 500, strict=False) for row in db.scalars(q.where(Upload.id.in_(batch)))]
    for upload in expired:
        delete_upload_files(settings, upload.tenant_id, upload.id)
        reason = "expired before completion" if upload.status == UploadStatus.PENDING else "expired unused"
        upload.status, upload.deleted_at, upload.error = UploadStatus.DELETED, now, reason
    return len(expired)


def delete_upload_files(settings, tenant_id: uuid.UUID, upload_id: uuid.UUID) -> None:
    """Delete an upload's local directory and, with the S3 backend, its stored object."""
    shutil.rmtree(upload_dir(settings.data_dir, tenant_id, upload_id), ignore_errors=True)
    if settings.storage_backend == "s3":
        from video_studio.objectstore import from_settings

        from_settings(settings).delete_prefix(f"tenants/{tenant_id}/uploads/{upload_id}/")
