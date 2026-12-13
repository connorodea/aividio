"""Magic Clips batch planner, quota admission, and vertical captioned Shorts renderer (VS-07-003).

Discovers top-scoring non-overlapping viral moments from an uploaded long-form video via `clips.py`,
enforces per-plan long-source caps and clip-only render-seconds quota accounting, isolates tenant paths
with strict HTTP 404 semantics, renders `1080x1920@30fps` H.264+AAC vertical Shorts with burned-in
word-timed captions via process-isolated FFmpeg, and lists child clips ordered by score descending.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import subprocess
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, time
from pathlib import Path
from typing import TYPE_CHECKING, Final, Protocol

from PIL import Image, ImageDraw, ImageFont

from video_studio import captions, clips, ingest, longvideo, quotas
from video_studio.db import Batch, Job, Upload, UploadStatus
from video_studio.edit_ops import Word
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.render import (
    BT709,
    BT709_OUT,
    FONT_PATH,
    CaptionImage,
    RenderError,
    render_caption_png,
    verify_output,
)
from video_studio.timeline import (
    Asset,
    AudioClip,
    Caption,
    CaptionStyle,
    CaptionWord,
    Provenance,
    Timeline,
    VisualClip,
)

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

MAX_LONG_SOURCE_SECONDS: Final[dict[str, int]] = {
    "free": 900,
    "pro": 3600,
    "business": 10800,
}
MAX_CLIP_COUNT: Final[int] = 20

_SAFE_ENV_KEYS: Final[tuple[str, ...]] = ("PATH", "TMPDIR", "LANG", "LC_ALL", "HOME")
_DEFAULT_MAGIC_CAPTION_STYLE: Final[CaptionStyle] = CaptionStyle(
    font_size=70,
    text_color="#FFFFFF",
    stroke_color="#000000",
    stroke_width=6,
    box_color="#080C18E0",
    max_width_ratio=0.86,
    y_ratio=0.76,
)
_ACTIVE_WORD_RGBA: Final[tuple[int, int, int, int]] = (255, 225, 77, 255)


class MagicClipsError(RuntimeError):
    """Base error raised by Magic Clips."""


class MagicClipsValidationError(ValueError):
    """Invalid Magic Clips parameters or media validation failure."""


class MagicClipsNotFoundError(MagicClipsError):
    """Tenant isolation or path confinement failure (always HTTP 404, never 403)."""

    status_code: int = 404

    def __init__(self, message: str = "resource not found") -> None:
        super().__init__(message)
        self.status_code = 404


class MagicClipsQuotaExceededError(MagicClipsError):
    """Quota or plan cap denial (always HTTP 429)."""

    status_code: int = 429

    def __init__(self, reason: str, *, retry_after_s: int | None = None) -> None:
        super().__init__(reason)
        self.status_code = 429
        self.reason = reason
        self.retry_after_s = retry_after_s


class AudioTranscriber(Protocol):
    """Injectable word-level speech transcriber protocol."""

    def transcribe_words(self, wav_path: Path, *, language: str | None = "en") -> list[Word]: ...


class WhisperAudioTranscriber:
    """Default adapter delegating word-level alignment to `video_studio.align.WhisperAligner`."""

    def __init__(self) -> None:
        from video_studio.align import WhisperAligner

        self._aligner = WhisperAligner()

    def transcribe_words(self, wav_path: Path, *, language: str | None = "en") -> list[Word]:
        aligned = self._aligner.words(wav_path, language=language)
        return [Word(w.text, w.start_ms, w.end_ms) for w in aligned]


@dataclass(frozen=True)
class TenantMagicClipsContext:
    tenant_id: uuid.UUID
    upload_id: uuid.UUID
    batch_id: uuid.UUID
    batch_dir: Path
    source_path: Path
    source_info: ingest.MediaInfo
    source_sha256: str


@dataclass(frozen=True)
class MagicClipChildJob:
    clip_index: int
    child_job_id: uuid.UUID
    batch_id: uuid.UUID
    parent_upload_id: uuid.UUID
    start_ms: int
    end_ms: int
    duration_ms: int
    render_seconds: int
    score: float
    reasons: tuple[str, ...]
    title: str
    virality: dict[str, int]
    hook_preview: str
    transcript_text: str
    output_mp4_path: Path
    srt_path: Path
    timeline_path: Path
    verify_json_path: Path

    def to_manifest_entry(self) -> dict:
        return {
            "clip_index": self.clip_index,
            "child_job_id": str(self.child_job_id),
            "batch_id": str(self.batch_id),
            "parent_upload_id": str(self.parent_upload_id),
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "duration_ms": self.duration_ms,
            "render_seconds": self.render_seconds,
            "score": round(self.score, 6),
            "reasons": list(self.reasons),
            "title": self.title,
            "virality": dict(self.virality),
            "hook_preview": self.hook_preview,
            "transcript_text": self.transcript_text,
            "output_mp4_path": str(self.output_mp4_path),
            "srt_path": str(self.srt_path),
            "timeline_path": str(self.timeline_path),
            "verify_json_path": str(self.verify_json_path),
        }

    @classmethod
    def from_manifest_entry(cls, item: dict) -> MagicClipChildJob:
        return cls(
            clip_index=int(item["clip_index"]),
            child_job_id=uuid.UUID(str(item["child_job_id"])),
            batch_id=uuid.UUID(str(item["batch_id"])),
            parent_upload_id=uuid.UUID(str(item["parent_upload_id"])),
            start_ms=int(item["start_ms"]),
            end_ms=int(item["end_ms"]),
            duration_ms=int(item["duration_ms"]),
            render_seconds=int(item["render_seconds"]),
            score=float(item["score"]),
            reasons=tuple(str(r) for r in item.get("reasons") or ()),
            title=str(item.get("title") or ""),
            virality={str(k): int(v) for k, v in (item.get("virality") or {}).items()},
            hook_preview=str(item.get("hook_preview") or ""),
            transcript_text=str(item.get("transcript_text") or ""),
            output_mp4_path=Path(str(item["output_mp4_path"])),
            srt_path=Path(str(item["srt_path"])),
            timeline_path=Path(str(item["timeline_path"])),
            verify_json_path=Path(str(item["verify_json_path"])),
        )


@dataclass(frozen=True)
class MagicClipsBatchResult:
    batch_id: uuid.UUID
    tenant_id: uuid.UUID
    parent_upload_id: uuid.UUID
    source_duration_ms: int
    planned_render_seconds: int
    updated_usage: quotas.Usage
    manifest_path: Path
    clips: list[MagicClipChildJob]


def _scrubbed_env() -> dict[str, str]:
    """Minimal environment passed to ffmpeg/ffprobe child processes."""
    return {key: os.environ[key] for key in _SAFE_ENV_KEYS if key in os.environ}


def _run_isolated(cmd: list[str], *, timeout_s: int = 240) -> subprocess.CompletedProcess[bytes]:
    try:
        proc = run_bounded(
            cmd,
            timeout=float(timeout_s),
            cpu_limit=True,
            env=_scrubbed_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise MagicClipsError(f"media process timed out after {timeout_s}s") from exc
    except OutputLimitExceeded as exc:
        raise MagicClipsError(f"media process output exceeded limit: {exc}") from exc
    if proc.returncode != 0:
        detail = proc.stderr.decode(errors="replace")[-2000:]
        raise MagicClipsError(f"media command failed ({proc.returncode}): {detail}")
    return proc


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _atomic_write_text(dest: Path, content: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def _stage_immutable_file(src: Path, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and _sha256_file(dest) == _sha256_file(src):
        return dest
    tmp_dest = dest.with_name(f".{dest.name}.{uuid.uuid4().hex}.tmp")
    try:
        try:
            os.link(src, tmp_dest)
        except OSError:
            shutil.copyfile(src, tmp_dest)
        os.replace(tmp_dest, dest)
    finally:
        tmp_dest.unlink(missing_ok=True)
    return dest


def clip_render_seconds(duration_ms: int) -> int:
    """Whole billed seconds for a clip duration in ms, matching `quotas.charge`."""
    return (max(int(duration_ms), 0) + 999) // 1000


def _check_source_and_concurrency(
    plan: quotas.Plan,
    usage: quotas.Usage,
    *,
    source_duration_ms: int,
    now: datetime,
) -> None:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")

    max_source_s = MAX_LONG_SOURCE_SECONDS.get(plan.name, plan.max_upload_seconds)
    source_s = clip_render_seconds(source_duration_ms)
    if source_s > max_source_s:
        raise MagicClipsQuotaExceededError(
            reason=(
                f"source video length ({source_s}s) exceeds the {plan.name} plan's "
                f"{max_source_s}s Magic Clips limit; upgrade your plan for longer videos"
            )
        )

    if usage.jobs_running >= plan.max_concurrent_jobs:
        raise MagicClipsQuotaExceededError(
            reason="concurrency limit reached",
            retry_after_s=quotas.CONCURRENCY_RETRY_S,
        )


def check_magic_clips_quota(
    plan: quotas.Plan,
    usage: quotas.Usage,
    *,
    source_duration_ms: int,
    selected_clips: Sequence[clips.Clip],
    now: datetime,
    anchor_day: int | None = None,
) -> tuple[int, quotas.Usage]:
    """Validate plan source cap, concurrency, per-clip cap, and monthly render quota for produced clips."""
    _check_source_and_concurrency(
        plan,
        usage,
        source_duration_ms=source_duration_ms,
        now=now,
    )

    planned_render_seconds = 0
    for cand in selected_clips:
        c_sec = clip_render_seconds(cand.end_ms - cand.start_ms)
        if c_sec > plan.max_video_seconds:
            raise MagicClipsQuotaExceededError(
                reason=(
                    f"clip duration ({c_sec}s) exceeds the {plan.name} plan's {plan.max_video_seconds}s per-clip limit"
                )
            )
        planned_render_seconds += c_sec

    if usage.render_seconds_used + planned_render_seconds > plan.monthly_render_seconds:
        reset = datetime.combine(
            quotas.next_period_start(usage.period_start, anchor_day),
            time.min,
            tzinfo=now.tzinfo,
        )
        wait = max(math.ceil((reset - now).total_seconds()), 0)
        raise MagicClipsQuotaExceededError(
            reason="monthly render quota exceeded",
            retry_after_s=wait,
        )

    updated_usage = replace(
        usage,
        render_seconds_used=max(usage.render_seconds_used, 0) + planned_render_seconds,
    )
    return planned_render_seconds, updated_usage


def _parse_uuid_or_404(raw: uuid.UUID | str | None) -> uuid.UUID:
    if raw is None:
        raise MagicClipsNotFoundError("resource not found")
    if isinstance(raw, uuid.UUID):
        return raw
    if not isinstance(raw, str):
        raise MagicClipsNotFoundError("resource not found")
    cleaned = raw.strip()
    if not cleaned or "\x00" in cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned:
        raise MagicClipsNotFoundError("resource not found")
    try:
        parsed = uuid.UUID(cleaned)
    except ValueError as exc:
        raise MagicClipsNotFoundError("resource not found") from exc
    if str(parsed) != cleaned.lower():
        raise MagicClipsNotFoundError("resource not found")
    return parsed


def _ensure_confined_no_symlinks(
    target: Path,
    storage_root: Path,
    *,
    allow_missing_leaf: bool = False,
) -> Path:
    if storage_root.is_symlink():
        raise MagicClipsNotFoundError("resource not found")
    root_real = storage_root.resolve()
    try:
        rel = target.relative_to(storage_root)
    except ValueError as exc:
        raise MagicClipsNotFoundError("resource not found") from exc

    cur = storage_root
    for part in rel.parts:
        if part in ("", ".", ".."):
            raise MagicClipsNotFoundError("resource not found")
        cur = cur / part
        if cur.is_symlink():
            raise MagicClipsNotFoundError("resource not found")

    if not allow_missing_leaf and not target.exists():
        raise MagicClipsNotFoundError("resource not found")

    resolved = target.resolve()
    if not resolved.is_relative_to(root_real):
        raise MagicClipsNotFoundError("resource not found")
    return resolved


def _foreign_tenant_has_resource(
    storage_root: Path,
    tenant_id: uuid.UUID,
    subdir: str,
    resource_id: uuid.UUID,
) -> bool:
    tenants_dir = storage_root / "tenants"
    if not tenants_dir.is_dir():
        return False
    for child in tenants_dir.iterdir():
        if child.name == str(tenant_id) or not child.is_dir():
            continue
        if (child / subdir / str(resource_id)).exists():
            return True
    return False


def _ffprobe_isolated(path: Path, *, demuxer: str, timeout_s: int = ingest.PROBE_TIMEOUT_S) -> dict:
    exe = shutil.which("ffprobe")
    if not exe:
        raise MagicClipsError("ffprobe is not installed")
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
        "-f",
        demuxer,
        str(path),
    ]
    proc = _run_isolated(cmd, timeout_s=timeout_s)
    try:
        return json.loads(proc.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MagicClipsValidationError("video metadata could not be decoded") from exc


def _probe_long_source(path: Path) -> ingest.MediaInfo:
    try:
        family = ingest.sniff(path)
    except (ingest.UploadRejected, OSError) as exc:
        raise MagicClipsValidationError("source upload is not a supported MP4, MOV, WebM, or MKV video") from exc

    expected_demuxer = ingest.FAMILY_DEMUXERS[family]
    info = _ffprobe_isolated(path, demuxer=expected_demuxer)
    fmt = info.get("format") or {}
    container = ingest.CONTAINERS.get(fmt.get("format_name", ""))
    if container is None or container != expected_demuxer:
        raise MagicClipsValidationError("source upload container mismatch")

    streams = info.get("streams") or []
    videos = [
        s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")
    ]
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    if not videos or not audios:
        raise MagicClipsValidationError("Magic Clips source video requires both video and audio streams")

    v_stream = videos[0]
    a_stream = audios[0]
    v_codec = str(v_stream.get("codec_name") or "")
    a_codec = str(a_stream.get("codec_name") or "")
    if v_codec not in ingest.VIDEO_CODECS:
        raise MagicClipsValidationError(f"unsupported video codec {v_codec}")

    width = int(v_stream.get("width") or 0)
    height = int(v_stream.get("height") or 0)
    if not (16 <= width <= ingest.MAX_DIMENSION and 16 <= height <= ingest.MAX_DIMENSION):
        raise MagicClipsValidationError("source video dimensions outside allowed bounds")

    try:
        duration_s = float(fmt.get("duration") or v_stream.get("duration") or 0.0)
    except (TypeError, ValueError) as exc:
        raise MagicClipsValidationError("source video has no readable duration") from exc
    if duration_s <= 0:
        raise MagicClipsValidationError("source video duration must be positive")

    return ingest.MediaInfo(
        container=container,
        duration_ms=max(1, round(duration_s * 1000)),
        width=width,
        height=height,
        fps=ingest._fps(v_stream),
        video_codec=v_codec,
        audio_codec=a_codec,
        rotation=ingest._rotation(v_stream),
    )


def resolve_tenant_magic_clips_batch(
    storage_root: Path,
    tenant_id: uuid.UUID | str,
    upload_id: uuid.UUID | str,
    batch_id: uuid.UUID | str,
    *,
    session: Session | None = None,
    require_existing_batch: bool = False,
) -> TenantMagicClipsContext:
    """Validate tenant ownership, upload readiness, batch ownership, and symlink-free path confinement."""
    t_uid = _parse_uuid_or_404(tenant_id)
    u_uid = _parse_uuid_or_404(upload_id)
    b_uid = _parse_uuid_or_404(batch_id)

    if session is not None:
        upload_row = session.get(Upload, u_uid)
        if (
            upload_row is None
            or upload_row.tenant_id != t_uid
            or upload_row.deleted_at is not None
            or upload_row.status != UploadStatus.READY
        ):
            raise MagicClipsNotFoundError("resource not found")

        batch_row = session.get(Batch, b_uid)
        if batch_row is not None and batch_row.tenant_id != t_uid:
            raise MagicClipsNotFoundError("resource not found")
        if require_existing_batch and batch_row is None:
            manifest_candidate = storage_root / "tenants" / str(t_uid) / "batches" / str(b_uid)
            if not manifest_candidate.is_dir():
                raise MagicClipsNotFoundError("resource not found")

    if _foreign_tenant_has_resource(storage_root, t_uid, "uploads", u_uid) or _foreign_tenant_has_resource(
        storage_root, t_uid, "batches", b_uid
    ):
        raise MagicClipsNotFoundError("resource not found")

    batch_dir = storage_root / "tenants" / str(t_uid) / "batches" / str(b_uid)
    _ensure_confined_no_symlinks(batch_dir, storage_root, allow_missing_leaf=not require_existing_batch)

    src_path = ingest.source_path(storage_root, t_uid, u_uid)
    _ensure_confined_no_symlinks(src_path, storage_root, allow_missing_leaf=False)
    if not src_path.is_file():
        raise MagicClipsNotFoundError("resource not found")

    info = _probe_long_source(src_path)
    sha256 = _sha256_file(src_path)
    return TenantMagicClipsContext(
        tenant_id=t_uid,
        upload_id=u_uid,
        batch_id=b_uid,
        batch_dir=batch_dir,
        source_path=src_path,
        source_info=info,
        source_sha256=sha256,
    )


def _extract_16k_wav_isolated(src_path: Path, *, container: str, out_wav: Path, timeout_s: int = 240) -> Path:
    ffmpeg_exe = shutil.which("ffmpeg")
    if not ffmpeg_exe:
        raise MagicClipsError("ffmpeg is not installed")
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    tmp_wav = out_wav.with_name(f".{out_wav.name}.{uuid.uuid4().hex}.partial.wav")
    cmd = [
        ffmpeg_exe,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-protocol_whitelist",
        "file",
        "-f",
        container,
        "-i",
        str(src_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(longvideo.AUDIO_WAV_RATE),
        "-c:a",
        "pcm_s16le",
        "-f",
        "wav",
        str(tmp_wav),
    ]
    try:
        _run_isolated(cmd, timeout_s=timeout_s)
        os.replace(tmp_wav, out_wav)
    finally:
        tmp_wav.unlink(missing_ok=True)
    return out_wav


def _cues_from_words(words: Sequence[Word], max_words: int = captions.MAX_WORDS) -> list[captions.Cue]:
    cues: list[captions.Cue] = []
    buf: list[Word] = []

    def flush() -> None:
        if not buf:
            return
        start_ms = buf[0].start_ms
        end_ms = max(start_ms + 1, buf[-1].end_ms)
        text = " ".join(w.text.strip() for w in buf if w.text.strip())
        if text:
            cues.append(
                captions.Cue(
                    text=text,
                    start_ms=start_ms,
                    duration_ms=end_ms - start_ms,
                    words=tuple((w.text.strip(), w.start_ms, w.end_ms) for w in buf if w.text.strip()),
                )
            )
        buf.clear()

    for w in words:
        if buf and (len(buf) >= max_words or w.start_ms - buf[-1].end_ms > 700):
            flush()
        buf.append(w)
        if w.text.rstrip().endswith((".", "?", "!")):
            flush()
    flush()
    return cues


def plan_magic_clips_batch(
    ctx: TenantMagicClipsContext,
    *,
    min_s: int = 15,
    max_s: int = 60,
    count: int = 5,
    cuts: Sequence[int] = (),
    words: Sequence[Word] | None = None,
    srt_text: str | None = None,
    segments: Sequence[clips.Segment] | None = None,
    transcriber: AudioTranscriber | None = None,
    language: str | None = "en",
) -> tuple[list[clips.Clip], list[captions.Cue]]:
    """Transcribe (or parse SRT/segments) and discover top non-overlapping moments via `clips.find_clips`."""
    clips.check_bounds(min_s, max_s)
    if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= MAX_CLIP_COUNT:
        raise ValueError(f"count must be an integer in 1..{MAX_CLIP_COUNT}")

    if srt_text is not None:
        parsed_segments = clips.parse_srt(srt_text)
        all_cues: list[captions.Cue] = []
        for seg in parsed_segments:
            all_cues.extend(
                captions.cues_for_sentence(
                    seg.text,
                    seg.start_ms,
                    max(1, seg.end_ms - seg.start_ms),
                )
            )
    elif segments is not None:
        parsed_segments = list(segments)
        all_cues = []
        for seg in parsed_segments:
            all_cues.extend(
                captions.cues_for_sentence(
                    seg.text,
                    seg.start_ms,
                    max(1, seg.end_ms - seg.start_ms),
                )
            )
    else:
        if words is None:
            wav_path = ctx.batch_dir / "work" / "source_16k.wav"
            _extract_16k_wav_isolated(
                ctx.source_path,
                container=ctx.source_info.container,
                out_wav=wav_path,
            )
            active_transcriber = transcriber or WhisperAudioTranscriber()
            timed_words = active_transcriber.transcribe_words(wav_path, language=language)
        else:
            timed_words = list(words)

        word_tuples = [(w.text, w.start_ms, w.end_ms) for w in timed_words]
        parsed_segments = longvideo.segments_from_words(word_tuples, max_gap_ms=700, max_len_ms=12_000)
        all_cues = _cues_from_words(timed_words)

    found = clips.find_clips(
        parsed_segments,
        min_s=min_s,
        max_s=max_s,
        count=count,
        scene_cuts_ms=cuts if cuts else None,
    )
    # Sort strictly by score descending, tie-broken by start_ms ascending (VS-07-003 Acceptance #2)
    ranked = sorted(found, key=lambda c: (-c.score, c.start_ms))
    return ranked, all_cues


def _shift_cues_and_captions_for_clip(
    all_cues: Sequence[captions.Cue],
    clip_start_ms: int,
    clip_end_ms: int,
) -> tuple[list[captions.Cue], list[Caption]]:
    clip_dur_ms = max(1, clip_end_ms - clip_start_ms)
    shifted_cues: list[captions.Cue] = []
    timeline_captions: list[Caption] = []

    for cue in all_cues:
        cue_end = cue.start_ms + cue.duration_ms
        if cue_end <= clip_start_ms or cue.start_ms >= clip_end_ms:
            continue
        local_start = max(0, cue.start_ms - clip_start_ms)
        local_end = min(clip_dur_ms, cue_end - clip_start_ms)
        local_dur = max(1, local_end - local_start)
        if local_start + local_dur > clip_dur_ms:
            local_dur = clip_dur_ms - local_start
        if local_dur <= 0:
            continue

        local_word_tuples: list[tuple[str, int, int]] = []
        caption_words: list[CaptionWord] = []
        if cue.words:
            for w_text, w_start, w_end in cue.words:
                if w_end <= clip_start_ms or w_start >= clip_end_ms:
                    continue
                lw_start = max(local_start, w_start - clip_start_ms)
                lw_end = min(local_start + local_dur, max(lw_start + 1, w_end - clip_start_ms))
                if lw_end > lw_start and w_text:
                    local_word_tuples.append((w_text, lw_start, lw_end))
                    caption_words.append(CaptionWord(text=w_text[:100], start_ms=lw_start, end_ms=lw_end))

        shifted_cues.append(
            captions.Cue(
                text=cue.text,
                start_ms=local_start,
                duration_ms=local_dur,
                words=tuple(local_word_tuples) if local_word_tuples else None,
            )
        )
        timeline_captions.append(
            Caption(
                text=cue.text[:200],
                start_ms=local_start,
                duration_ms=local_dur,
                words=caption_words if caption_words else None,
            )
        )
    return shifted_cues, timeline_captions


def _hex_rgba(value: str) -> tuple[int, int, int, int]:
    raw = value.lstrip("#")
    r, g, b = (int(raw[i : i + 2], 16) for i in (0, 2, 4))
    alpha = int(raw[6:8], 16) if len(raw) == 8 else 255
    return r, g, b, alpha


def _render_word_highlight_banner(
    tokens: Sequence[str],
    active_idx: int,
    style: CaptionStyle,
    width: int,
    height: int,
    out: Path,
) -> CaptionImage:
    font = ImageFont.truetype(str(FONT_PATH), style.font_size)
    probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    max_w = int(width * style.max_width_ratio)

    lines: list[list[tuple[int, str]]] = []
    for idx, tok in enumerate(tokens):
        if not lines:
            lines.append([(idx, tok)])
            continue
        trial = " ".join([*(t for _, t in lines[-1]), tok])
        if probe.textlength(trial, font=font) <= max_w:
            lines[-1].append((idx, tok))
        else:
            lines.append([(idx, tok)])

    line_h = int(style.font_size * 1.24)
    pad = style.font_size // 3 + style.stroke_width
    line_strs = [" ".join(t for _, t in ln) for ln in lines]
    text_w = max(int(probe.textlength(s, font=font)) for s in line_strs)
    box_w = text_w + 2 * pad
    box_h = line_h * len(lines) + 2 * pad

    img = Image.new("RGBA", (box_w, box_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    if style.box_color:
        draw.rounded_rectangle([0, 0, box_w - 1, box_h - 1], radius=pad, fill=_hex_rgba(style.box_color))

    base_rgba = _hex_rgba(style.text_color)
    stroke_rgba = _hex_rgba(style.stroke_color)
    space_w = draw.textlength(" ", font=font)

    for row_idx, ln in enumerate(lines):
        cursor_x = (box_w - draw.textlength(line_strs[row_idx], font=font)) / 2
        cursor_y = pad + row_idx * line_h
        for col_idx, (w_idx, tok) in enumerate(ln):
            fill_rgba = _ACTIVE_WORD_RGBA if w_idx == active_idx else base_rgba
            draw.text(
                (cursor_x, cursor_y),
                tok,
                font=font,
                fill=fill_rgba,
                stroke_width=style.stroke_width,
                stroke_fill=stroke_rgba,
            )
            cursor_x += draw.textlength(tok, font=font)
            if col_idx + 1 < len(ln):
                cursor_x += space_w

    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out, format="PNG")
    x = (width - box_w) // 2
    y = min(max(int(height * style.y_ratio) - box_h // 2, 0), height - box_h)
    return CaptionImage(out, x, y)


def _build_clip_caption_overlays(tl: Timeline, work_dir: Path) -> list[tuple[float, float, CaptionImage]]:
    overlays: list[tuple[float, float, CaptionImage]] = []
    cap_dir = work_dir / "captions"
    cap_dir.mkdir(parents=True, exist_ok=True)

    for cue_idx, cue in enumerate(tl.captions()):
        cue_start = cue.start_ms
        cue_end = min(tl.duration_ms, cue.start_ms + cue.duration_ms)
        if cue_end <= cue_start:
            continue
        if cue.words:
            tokens = [cw.text for cw in cue.words]
            for w_idx, cw in enumerate(cue.words):
                w_start = max(cue_start, cw.start_ms)
                next_start = cue.words[w_idx + 1].start_ms if w_idx + 1 < len(cue.words) else cue_end
                w_end = min(cue_end, max(cw.end_ms, next_start))
                if w_end <= w_start:
                    continue
                ci = _render_word_highlight_banner(
                    tokens,
                    w_idx,
                    tl.caption_style,
                    tl.width,
                    tl.height,
                    cap_dir / f"cue_{cue_idx:03d}_w_{w_idx:02d}.png",
                )
                overlays.append((w_start / 1000.0, w_end / 1000.0, ci))
        else:
            ci = render_caption_png(
                cue.text,
                tl.caption_style,
                tl.width,
                tl.height,
                cap_dir / f"cue_{cue_idx:03d}.png",
            )
            overlays.append((cue_start / 1000.0, cue_end / 1000.0, ci))
    return overlays


def _hook_preview(text: str, max_chars: int = 96) -> str:
    cleaned = " ".join(text.split()).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[:max_chars].rsplit(" ", 1)[0] + "..."


def _render_single_magic_clip(
    ctx: TenantMagicClipsContext,
    *,
    storage_root: Path,
    clip_index: int,
    child_job_id: uuid.UUID,
    cand: clips.Clip,
    all_cues: Sequence[captions.Cue],
    caption_style: CaptionStyle,
    width: int,
    height: int,
    fps: int,
    timeout_s: int,
) -> MagicClipChildJob:
    ffmpeg_exe = shutil.which("ffmpeg")
    if not ffmpeg_exe:
        raise MagicClipsError("ffmpeg is not installed")

    if _foreign_tenant_has_resource(storage_root, ctx.tenant_id, "jobs", child_job_id):
        raise MagicClipsNotFoundError("resource not found")
    child_dir = storage_root / "tenants" / str(ctx.tenant_id) / "jobs" / str(child_job_id)
    _ensure_confined_no_symlinks(child_dir, storage_root, allow_missing_leaf=True)
    child_dir.mkdir(parents=True, exist_ok=True)

    start_ms = max(0, min(cand.start_ms, ctx.source_info.duration_ms - 1))
    end_ms = max(start_ms + 1, min(cand.end_ms, ctx.source_info.duration_ms))
    duration_ms = end_ms - start_ms
    render_s = clip_render_seconds(duration_ms)

    ext = ".mp4" if ctx.source_info.container == "mov" else ".mkv"
    rel_src = f"assets/source{ext}"
    staged_src = _stage_immutable_file(ctx.source_path, child_dir / rel_src)

    shifted_cues, tl_captions = _shift_cues_and_captions_for_clip(all_cues, start_ms, end_ms)
    srt_path = child_dir / "captions.srt"
    _atomic_write_text(srt_path, captions.to_srt(shifted_cues))

    prov = Provenance(
        source="upload",
        license="customer-owned",
        upload_id=str(ctx.upload_id),
    )
    tl = Timeline(
        width=width,
        height=height,
        fps=fps,
        duration_ms=duration_ms,
        assets=[
            Asset(
                id="source_video",
                kind="video",
                path=rel_src,
                sha256=ctx.source_sha256,
                provenance=prov,
            ),
            Asset(
                id="source_audio",
                kind="audio",
                path=rel_src,
                sha256=ctx.source_sha256,
                provenance=prov,
            ),
        ],
        items=[
            VisualClip(
                asset_id="source_video",
                start_ms=0,
                duration_ms=duration_ms,
                motion="none",
            ),
            AudioClip(
                asset_id="source_audio",
                start_ms=0,
                duration_ms=duration_ms,
                gain_db=0.0,
            ),
            *tl_captions,
        ],
        caption_style=caption_style,
    )
    tl = Timeline.model_validate_json(tl.model_dump_json())
    timeline_path = child_dir / "timeline.json"
    _atomic_write_text(timeline_path, tl.model_dump_json(indent=2))

    work_dir = child_dir / "work"
    overlays = _build_clip_caption_overlays(tl, work_dir)

    inputs: list[str] = [
        "-protocol_whitelist",
        "file",
        "-f",
        ctx.source_info.container,
        "-i",
        str(staged_src),
    ]
    for _, _, cap_img in overlays:
        inputs += [
            "-protocol_whitelist",
            "file",
            "-f",
            "png_pipe",
            "-i",
            str(cap_img.path),
        ]

    start_s = start_ms / 1000.0
    end_s = end_ms / 1000.0
    dur_s = duration_ms / 1000.0
    filters: list[str] = [
        f"[0:v]trim=start={start_s:.3f}:end={end_s:.3f},setpts=PTS-STARTPTS,"
        f"scale={width}:{height}:force_original_aspect_ratio=increase:flags=lanczos,"
        f"crop={width}:{height},fps={fps},setsar=1,format=yuv420p,{BT709}[base_v]",
        f"[0:a:0]atrim=start={start_s:.3f}:end={end_s:.3f},asetpts=PTS-STARTPTS,"
        f"aresample=44100,aformat=channel_layouts=stereo[aout]",
    ]
    cur_v = "base_v"
    for cap_idx, (c_start, c_end, cap_img) in enumerate(overlays):
        nxt_v = f"vcap_{cap_idx}"
        filters.append(
            f"[{cur_v}][{1 + cap_idx}:v]overlay=x={cap_img.x}:y={cap_img.y}:"
            f"enable='gte(t,{c_start:.3f})*lt(t,{c_end:.3f})'[{nxt_v}]"
        )
        cur_v = nxt_v

    output_mp4 = child_dir / "output.mp4"
    tmp_out = child_dir / f".output.{uuid.uuid4().hex}.partial.mp4"
    cmd = [
        ffmpeg_exe,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        *inputs,
        "-filter_complex",
        ";".join(filters),
        "-map",
        f"[{cur_v}]",
        "-map",
        "[aout]",
        *BT709_OUT,
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "19",
        "-pix_fmt",
        "yuv420p",
        "-r",
        str(fps),
        "-c:a",
        "aac",
        "-b:a",
        "160k",
        "-ar",
        "44100",
        "-t",
        f"{dur_s:.3f}",
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
        str(tmp_out),
    ]
    try:
        _run_isolated(cmd, timeout_s=timeout_s)
        os.replace(tmp_out, output_mp4)
    finally:
        tmp_out.unlink(missing_ok=True)

    out_probe = _ffprobe_isolated(output_mp4, demuxer="mov")
    out_videos = [s for s in (out_probe.get("streams") or []) if s.get("codec_type") == "video"]
    if not out_videos or abs(ingest._fps(out_videos[0]) - fps) > 1.0:
        raise MagicClipsError("rendered clip FPS did not match timeline contract")

    try:
        probe_summary = verify_output(output_mp4, tl, tolerance_ms=150)
    except RenderError as exc:
        raise MagicClipsError(str(exc)) from exc

    virality_dict = cand.virality.as_dict()
    verify_payload = {
        **probe_summary,
        "fps": ingest._fps(out_videos[0]),
        "clip_index": clip_index,
        "child_job_id": str(child_job_id),
        "batch_id": str(ctx.batch_id),
        "parent_upload_id": str(ctx.upload_id),
        "source_window_ms": [start_ms, end_ms],
        "render_seconds": render_s,
        "score": round(cand.score, 6),
        "reasons": list(cand.reasons),
        "title": cand.title,
        "virality": virality_dict,
    }
    verify_path = child_dir / "verify.json"
    _atomic_write_text(verify_path, json.dumps(verify_payload, indent=2))

    return MagicClipChildJob(
        clip_index=clip_index,
        child_job_id=child_job_id,
        batch_id=ctx.batch_id,
        parent_upload_id=ctx.upload_id,
        start_ms=start_ms,
        end_ms=end_ms,
        duration_ms=duration_ms,
        render_seconds=render_s,
        score=cand.score,
        reasons=cand.reasons,
        title=cand.title,
        virality=virality_dict,
        hook_preview=_hook_preview(cand.text),
        transcript_text=cand.text,
        output_mp4_path=output_mp4,
        srt_path=srt_path,
        timeline_path=timeline_path,
        verify_json_path=verify_path,
    )


def render_magic_clips_batch(
    *,
    storage_root: Path,
    tenant_id: uuid.UUID | str,
    upload_id: uuid.UUID | str,
    batch_id: uuid.UUID | str,
    plan: quotas.Plan,
    usage: quotas.Usage,
    now: datetime,
    anchor_day: int | None = None,
    min_s: int = 15,
    max_s: int = 60,
    count: int = 5,
    cuts: Sequence[int] = (),
    words: Sequence[Word] | None = None,
    srt_text: str | None = None,
    transcriber: AudioTranscriber | None = None,
    language: str | None = "en",
    child_job_ids: Sequence[uuid.UUID | str] | None = None,
    caption_style: CaptionStyle | None = None,
    session: Session | None = None,
    width: int = 1080,
    height: int = 1920,
    fps: int = 30,
    timeout_s: int = 240,
) -> MagicClipsBatchResult:
    """Plan, quota-check, and render N vertical captioned Shorts (`1080x1920@30fps`) from a long upload."""
    ctx = resolve_tenant_magic_clips_batch(
        storage_root,
        tenant_id,
        upload_id,
        batch_id,
        session=session,
    )
    # Pre-check source duration cap & concurrency before running ASR / FFmpeg work
    _check_source_and_concurrency(
        plan,
        usage,
        source_duration_ms=ctx.source_info.duration_ms,
        now=now,
    )

    selected_clips, all_cues = plan_magic_clips_batch(
        ctx,
        min_s=min_s,
        max_s=max_s,
        count=count,
        cuts=cuts,
        words=words,
        srt_text=srt_text,
        transcriber=transcriber,
        language=language,
    )
    planned_render_seconds, updated_usage = check_magic_clips_quota(
        plan,
        usage,
        source_duration_ms=ctx.source_info.duration_ms,
        selected_clips=selected_clips,
        now=now,
        anchor_day=anchor_day,
    )

    resolved_child_ids: list[uuid.UUID] = []
    if child_job_ids is not None:
        if len(child_job_ids) < len(selected_clips):
            raise ValueError("child_job_ids has fewer IDs than selected clips")
        for raw_cid in child_job_ids[: len(selected_clips)]:
            cid = _parse_uuid_or_404(raw_cid)
            if session is not None:
                job_row = session.get(Job, cid)
                if job_row is not None and job_row.tenant_id != ctx.tenant_id:
                    raise MagicClipsNotFoundError("resource not found")
            resolved_child_ids.append(cid)
    else:
        for rank in range(len(selected_clips)):
            resolved_child_ids.append(uuid.uuid5(ctx.batch_id, f"magic-clip-{rank + 1}"))

    style = caption_style or _DEFAULT_MAGIC_CAPTION_STYLE
    child_jobs: list[MagicClipChildJob] = []
    for idx, (cand, cid) in enumerate(zip(selected_clips, resolved_child_ids, strict=True), start=1):
        child_jobs.append(
            _render_single_magic_clip(
                ctx,
                storage_root=storage_root,
                clip_index=idx,
                child_job_id=cid,
                cand=cand,
                all_cues=all_cues,
                caption_style=style,
                width=width,
                height=height,
                fps=fps,
                timeout_s=timeout_s,
            )
        )

    child_jobs.sort(key=lambda c: (-c.score, c.start_ms))
    ctx.batch_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = ctx.batch_dir / "magic_clips_manifest.json"
    manifest_payload = {
        "batch_id": str(ctx.batch_id),
        "tenant_id": str(ctx.tenant_id),
        "parent_upload_id": str(ctx.upload_id),
        "source_duration_ms": ctx.source_info.duration_ms,
        "planned_render_seconds": planned_render_seconds,
        "clip_count": len(child_jobs),
        "clips": [c.to_manifest_entry() for c in child_jobs],
    }
    _atomic_write_text(manifest_path, json.dumps(manifest_payload, indent=2))

    return MagicClipsBatchResult(
        batch_id=ctx.batch_id,
        tenant_id=ctx.tenant_id,
        parent_upload_id=ctx.upload_id,
        source_duration_ms=ctx.source_info.duration_ms,
        planned_render_seconds=planned_render_seconds,
        updated_usage=updated_usage,
        manifest_path=manifest_path,
        clips=child_jobs,
    )


def list_magic_clips_for_parent(
    storage_root: Path,
    tenant_id: uuid.UUID | str,
    upload_id: uuid.UUID | str,
    *,
    batch_id: uuid.UUID | str | None = None,
    session: Session | None = None,
) -> list[MagicClipChildJob]:
    """List produced Magic Clips for a parent upload, strictly sorted by score descending."""
    t_uid = _parse_uuid_or_404(tenant_id)
    u_uid = _parse_uuid_or_404(upload_id)

    if batch_id is not None:
        ctx = resolve_tenant_magic_clips_batch(
            storage_root,
            t_uid,
            u_uid,
            batch_id,
            session=session,
            require_existing_batch=True,
        )
        manifest_file = ctx.batch_dir / "magic_clips_manifest.json"
        _ensure_confined_no_symlinks(manifest_file, storage_root, allow_missing_leaf=False)
        if not manifest_file.is_file():
            raise MagicClipsNotFoundError("resource not found")
        data = json.loads(manifest_file.read_text(encoding="utf-8"))
        if str(data.get("parent_upload_id")) != str(u_uid) or str(data.get("tenant_id")) != str(t_uid):
            raise MagicClipsNotFoundError("resource not found")
        items = [MagicClipChildJob.from_manifest_entry(it) for it in (data.get("clips") or [])]
        return sorted(items, key=lambda c: (-c.score, c.start_ms))

    # No explicit batch_id: validate upload ownership & scan tenant's own batches directory
    if session is not None:
        upload_row = session.get(Upload, u_uid)
        if (
            upload_row is None
            or upload_row.tenant_id != t_uid
            or upload_row.deleted_at is not None
            or upload_row.status != UploadStatus.READY
        ):
            raise MagicClipsNotFoundError("resource not found")
    if _foreign_tenant_has_resource(storage_root, t_uid, "uploads", u_uid):
        raise MagicClipsNotFoundError("resource not found")

    src_path = ingest.source_path(storage_root, t_uid, u_uid)
    _ensure_confined_no_symlinks(src_path, storage_root, allow_missing_leaf=False)

    batches_dir = storage_root / "tenants" / str(t_uid) / "batches"
    _ensure_confined_no_symlinks(batches_dir, storage_root, allow_missing_leaf=True)
    if not batches_dir.is_dir():
        return []

    collected: list[MagicClipChildJob] = []
    for entry in sorted(batches_dir.iterdir()):
        if entry.is_symlink() or not entry.is_dir():
            raise MagicClipsNotFoundError("resource not found")
        manifest_file = entry / "magic_clips_manifest.json"
        if not manifest_file.exists():
            continue
        _ensure_confined_no_symlinks(manifest_file, storage_root, allow_missing_leaf=False)
        data = json.loads(manifest_file.read_text(encoding="utf-8"))
        if str(data.get("parent_upload_id")) == str(u_uid) and str(data.get("tenant_id")) == str(t_uid):
            collected.extend(MagicClipChildJob.from_manifest_entry(it) for it in (data.get("clips") or []))
    return sorted(collected, key=lambda c: (-c.score, c.start_ms))


def resolve_caption_style(style_id: str | None) -> CaptionStyle:
    """Resolve an optional caption style ID from `caption_styles.STYLES` to a `CaptionStyle`."""
    if not style_id:
        return _DEFAULT_MAGIC_CAPTION_STYLE
    from video_studio.caption_styles import get_style

    return get_style(style_id).caption_style


def serialize_cues(cues: Sequence[captions.Cue]) -> list[dict]:
    """Serialize caption cues into JSON-safe dictionaries for storage in `Job.options`."""
    out: list[dict] = []
    for cue in cues:
        entry: dict = {
            "text": cue.text,
            "start_ms": int(cue.start_ms),
            "duration_ms": int(cue.duration_ms),
        }
        if cue.words:
            entry["words"] = [[str(t), int(s), int(e)] for t, s, e in cue.words]
        out.append(entry)
    return out


def deserialize_cues(raw: Sequence[dict] | None) -> list[captions.Cue]:
    """Reconstruct `captions.Cue` instances from serialized `Job.options` metadata."""
    out: list[captions.Cue] = []
    for item in raw or ():
        raw_words = item.get("words")
        words = (
            tuple((str(w[0]), int(w[1]), int(w[2])) for w in raw_words if isinstance(w, list | tuple) and len(w) == 3)
            if raw_words
            else None
        )
        out.append(
            captions.Cue(
                text=str(item.get("text") or ""),
                start_ms=int(item.get("start_ms") or 0),
                duration_ms=max(1, int(item.get("duration_ms") or 1)),
                words=words,
            )
        )
    return out


def render_magic_clip_job(
    *,
    storage_root: Path,
    tenant_id: uuid.UUID,
    job_id: uuid.UUID,
    upload_id: uuid.UUID,
    batch_id: uuid.UUID,
    spec: dict,
    timeout_s: int = 240,
    on_stage: Callable[[str], None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    on_progress: Callable[[float, str], None] | None = None,
) -> dict:
    """Execute one queued Magic Clips child job in the worker and return its result summary.

    Renders a single `1080x1920@30fps` H.264+AAC vertical Short with burned-in word-highlighted
    captions into `<storage_root>/tenants/<tenant_id>/jobs/<job_id>/output.mp4`, along with
    `captions.srt`, `timeline.json`, and `verify.json`.
    """
    from video_studio.pipeline import Cancelled

    def _check_cancel(stage_name: str) -> None:
        if is_cancelled and is_cancelled():
            raise Cancelled(stage_name)

    _check_cancel("prepare")
    if on_stage:
        on_stage("prepare")
    if on_progress:
        on_progress(0.05, "validating source video")

    ctx = resolve_tenant_magic_clips_batch(
        storage_root,
        tenant_id,
        upload_id,
        batch_id,
    )

    virality_raw = spec.get("virality") or {}
    virality = clips.Virality(
        total=int(virality_raw.get("total", 0)),
        shareability=int(virality_raw.get("shareability", 0)),
        hook_strength=int(virality_raw.get("hook_strength", 0)),
        story_quality=int(virality_raw.get("story_quality", 0)),
        emotional_impact=int(virality_raw.get("emotional_impact", 0)),
    )
    cand = clips.Clip(
        start_ms=int(spec["start_ms"]),
        end_ms=int(spec["end_ms"]),
        score=float(spec["score"]),
        text=str(spec.get("transcript_text") or ""),
        reasons=tuple(str(r) for r in (spec.get("reasons") or ())),
        title=str(spec.get("title") or ""),
        virality=virality,
    )
    all_cues = deserialize_cues(spec.get("cues"))
    style = resolve_caption_style(spec.get("caption_style"))
    width = int(spec.get("width", 1080))
    height = int(spec.get("height", 1920))
    fps = int(spec.get("fps", 30))
    clip_index = int(spec.get("clip_index", 1))

    _check_cancel("render")
    if on_stage:
        on_stage("render")
    if on_progress:
        on_progress(0.25, f"rendering clip {clip_index}")

    child = _render_single_magic_clip(
        ctx,
        storage_root=storage_root,
        clip_index=clip_index,
        child_job_id=job_id,
        cand=cand,
        all_cues=all_cues,
        caption_style=style,
        width=width,
        height=height,
        fps=fps,
        timeout_s=timeout_s,
    )

    _check_cancel("verify")
    if on_stage:
        on_stage("verify")
    if on_progress:
        on_progress(0.95, "verified vertical short")

    verify_data = json.loads(child.verify_json_path.read_text(encoding="utf-8"))
    actual_duration_ms = int(verify_data.get("duration_ms") or child.duration_ms)
    return {
        "kind": "magic_clip",
        "batch_id": str(batch_id),
        "parent_upload_id": str(upload_id),
        "clip_index": child.clip_index,
        "start_ms": child.start_ms,
        "end_ms": child.end_ms,
        "duration_ms": actual_duration_ms,
        "render_seconds": clip_render_seconds(actual_duration_ms),
        "width": int(verify_data.get("width") or width),
        "height": int(verify_data.get("height") or height),
        "fps": float(verify_data.get("fps") or fps),
        "size_bytes": int(verify_data.get("size_bytes") or child.output_mp4_path.stat().st_size),
        "score": round(child.score, 6),
        "reasons": list(child.reasons),
        "title": child.title,
        "virality": dict(child.virality),
        "hook_preview": child.hook_preview,
        "transcript_text": child.transcript_text,
        "caption_style": spec.get("caption_style"),
    }
