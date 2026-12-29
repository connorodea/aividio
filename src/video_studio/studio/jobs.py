"""The studio's jobs. Each runs inside the same job machinery as a video (claim, heartbeat, retry, cancel, quota),
picked by `Job.kind`; `Job.options` says which project and what to do, and `run` returns the summary stored as the
job result.

  studio_transcribe  words with timings                       -> transcript.txt/.srt/.vtt/.json
  studio_render      the project's current cut                -> output.mp4 (or .m4a), captions, edit.otio/.fcpxml/.edl
  studio_clips       the best short vertical clips            -> clip-1.mp4 ..., clips.json
  studio_cleanup     denoised, equalised, levelled sound      -> output.mp4 (or .m4a), as a new project
  studio_revoice     one phrase spoken again in a TTS voice   -> output.mp4 (or .m4a), as a new project
  studio_animate     a topic made into an animated video      -> output.mp4, production.json, as a new project

`duration_ms` in a result is the length of a video the job made: the plan's render quota is charged for it. A job that
only reads media (transcribe) reports `media_ms` instead.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import time
import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select

from video_studio import edit_ops as eo
from video_studio.config import Settings
from video_studio.db import Job, StudioEdit, StudioProject, session_scope, utcnow
from video_studio.pipeline import Cancelled
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.providers.base import ProviderError
from video_studio.render import RenderError, _ffmpeg
from video_studio.resolve_finish import Preset
from video_studio.studio import audio_fx, textedit, timeline_export
from video_studio.studio import transcript as tr
from video_studio.studio import usage as meter
from video_studio.studio.render import PUBLISH_SHORT_SIDES, RenderOptions, render_cut, verify
from video_studio.studio.sources import Source, locate
from video_studio.usage import CREATIVE_RENDER_KIND, TIMELINE_RENDER_KIND

log = logging.getLogger(__name__)
KINDS = (
    "studio_drive_import",
    "studio_publish",
    "studio_import",
    "studio_transcribe",
    "studio_render",
    "studio_clips",
    "studio_cleanup",
    "studio_revoice",
    "studio_animate",
    "studio_editing_stage",
    CREATIVE_RENDER_KIND,
    "film_ideas",
    "film_plan",
    "film_render",
    "film_fix",
    "film_export",
    "film_thumbnails",
    "film_titles",
    "film_style_test",
    "film_shot_preview",
    "film_shot_render",
    "tool_run",
    "auto_reframe",
    TIMELINE_RENDER_KIND,
)
WHISPER_MODELS = ("tiny", "tiny.en", "base", "base.en", "small", "small.en", "medium", "medium.en")
ProgressFn = Callable[[float, str], None]


class Context:
    """What a runner needs: the job, settings, its directory, and the three ways it talks to the job machinery."""

    def __init__(
        self,
        job: Job,
        settings: Settings,
        directory: Path,
        on_stage: Callable[[str], None],
        is_cancelled: Callable[[], bool],
        on_progress: ProgressFn,
        max_output_ms: int,
    ) -> None:
        self.job, self.settings, self.dir = job, settings, directory
        self.on_stage, self.is_cancelled, self.on_progress = on_stage, is_cancelled, on_progress
        self.max_output_ms = max_output_ms
        self.options = job.options or {}
        self.timeout = settings.render_timeout_s

    def stage(self, name: str, fraction: float = 0.0, detail: str = "") -> None:
        if self.is_cancelled():
            raise Cancelled(name)
        self.on_stage(name)
        self.on_progress(fraction, detail or name)


# ---------- project access ----------


def load_project(job: Job) -> StudioProject:
    with session_scope() as db:
        pid = (job.options or {}).get("project_id")
        project = db.get(StudioProject, uuid.UUID(pid)) if pid else None
        if project is None or project.tenant_id != job.tenant_id or project.deleted_at is not None:
            raise RenderError("the project was deleted")
        db.expunge(project)
        return project


def project_transcript(project: StudioProject) -> tr.Transcript:
    if not project.transcript:
        raise RenderError("the project has no transcript yet; transcribe it first")
    return tr.Transcript.from_json(project.transcript)


def project_edl(project: StudioProject, duration_ms: int) -> eo.Edl:
    return eo.Edl.from_json(project.edl) if project.edl else textedit.whole(duration_ms)


def derive_project(
    job: Job, parent: StudioProject, name: str, transcript: tr.Transcript | None, edl: eo.Edl | None, duration_ms: int
) -> uuid.UUID:
    """A new project whose media is this job's output, in the parent's folder."""
    with session_scope() as db:
        taken = set(db.scalars(select(StudioProject.name).where(StudioProject.tenant_id == job.tenant_id)))
        from video_studio.studio.sources import new_name

        child = StudioProject(
            tenant_id=job.tenant_id,
            name=new_name(name[:200], taken),
            folder=parent.folder,
            kind=parent.kind,
            source_job_id=job.id,
            duration_ms=duration_ms,
            transcript=transcript.to_json() if transcript else None,
            edl=edl.to_json() if edl else None,
            spec=parent.spec,
            tts_voice=parent.tts_voice,
        )
        db.add(child)
        db.flush()
        return child.id


# ---------- transcription ----------


def make_transcriber(settings: Settings, deadline: float, model: str):
    """Module-level so tests can replace speech recognition."""
    from video_studio.caption_pipeline import whisper_transcriber

    return whisper_transcriber(settings.model_copy(update={"upload_whisper_model": model}), deadline=deadline)


def cached_import_model(name: str) -> str:
    """Use an installed Whisper snapshot and tokenizer. A missing tokenizer would trigger a remote fallback."""
    try:
        from faster_whisper.utils import download_model

        path = Path(download_model(name, local_files_only=True))
    except (ImportError, OSError, ValueError):
        raise RenderError("the offline transcription model is unavailable") from None
    if not (path / "tokenizer.json").is_file() or not (path / "model.bin").is_file():
        raise RenderError("the offline transcription model is incomplete")
    return str(path)


def transcribe_source(ctx: Context, source: Source, work: Path, fraction: tuple[float, float]) -> tr.Transcript:
    from video_studio.caption_pipeline import _transcribe_with_timeout, extract_audio, transcribe_timeout_s

    model = ctx.options.get("model") or ctx.settings.studio_whisper_model or ctx.settings.upload_whisper_model
    if model not in WHISPER_MODELS:
        raise RenderError(f"unknown speech model {model!r}; choose one of {', '.join(WHISPER_MODELS)}")
    lo, hi = fraction
    wav = work / "audio.wav"
    ctx.stage("transcribe", lo, "reading the audio")
    extract_audio(source.path, source.container, wav, ctx.timeout, source.duration_ms)
    ctx.on_progress(lo + (hi - lo) * 0.2, "listening")
    limit = transcribe_timeout_s(source.duration_ms)
    language = ctx.options.get("language")
    engine_model = model
    if ctx.options.get("_transcribe_import"):
        if language != "en":
            model = model.removesuffix(".en")
        engine_model = cached_import_model(model)
    fn = make_transcriber(ctx.settings, time.monotonic() + limit, engine_model)
    engine_language = "jw" if ctx.options.get("_transcribe_import") and language == "jv" else language
    words, detected = _transcribe_with_timeout(fn, wav, engine_language, True, limit)
    if ctx.options.get("_transcribe_import") and detected == "jw":
        detected = "jv"
    labels = None
    if ctx.options.get("_transcribe_import") and words:
        from video_studio.diarize import supported_wav_labels

        ctx.stage("speakers", lo + (hi - lo) * 0.95, "grouping speakers")
        try:
            estimated = supported_wav_labels(wav, words)
            if estimated is not None:
                labels = tuple(estimated)
        except (OSError, ValueError, ArithmeticError):
            log.warning("Speaker labels unavailable for imported media")
    ctx.on_progress(hi, "transcribed")
    return tr.Transcript(tuple(words), detected or language, model, labels)


def write_transcript_files(directory: Path, transcript: tr.Transcript, edl: eo.Edl | None = None) -> None:
    for fmt in tr.FORMATS:
        text, _ = tr.render(transcript, fmt, edl)
        (directory / f"transcript.{fmt}").write_text(text, encoding="utf-8")


def _reference_status(matched: int, expected: int, recognized: int) -> str:
    if matched == expected == recognized:
        return "matched"
    return "partial" if matched else "unmatched"


def run_transcribe(ctx: Context) -> dict:
    project = load_project(ctx.job)
    ctx.stage("read", 0.02, "finding the media")
    source = locate(ctx.settings, project)
    transcript = transcribe_source(ctx, source, ctx.dir / "work", (0.05, 0.9))
    alignment = {}
    if reference_text := ctx.options.get("reference_text"):
        from dataclasses import replace

        from video_studio.align import match_reference, reference_words

        reference = reference_words(reference_text)
        matches = match_reference(reference, [word.text for word in transcript.words])
        transcript = replace(
            transcript,
            words=tuple(
                replace(word, text=matches[index]) if index in matches else word
                for index, word in enumerate(transcript.words)
            ),
        )
        alignment = {
            "reference_alignment": {
                "status": _reference_status(len(matches), len(reference), len(transcript.words)),
                "reference_words": len(reference),
                "matched_words": len(matches),
                "unmatched_reference_words": len(reference) - len(matches),
                "unmatched_recognized_words": len(transcript.words) - len(matches),
            }
        }
    ctx.dir.mkdir(parents=True, exist_ok=True)
    write_transcript_files(ctx.dir, transcript)
    with session_scope() as db:
        row = db.get(StudioProject, project.id)
        if row is None or row.deleted_at is not None:
            raise RenderError("the project was deleted")
        row.transcript, row.duration_ms = transcript.to_json(), source.duration_ms
        # A new transcript renumbers the words, so a cut made from the old numbering no longer means anything.
        if project.transcript:
            row.edl = None
    return {
        "kind": "studio_transcribe",
        **alignment,
        "project_id": str(project.id),
        "words": len(transcript.words),
        "language": transcript.language,
        "model": transcript.model,
        "media_ms": source.duration_ms,
        "usage": [meter.charge("media_minutes", meter.minutes(source.duration_ms))],
    }


# ---------- render ----------


def _caption_file(directory: Path, words: list[eo.Word]) -> None:
    (directory / "captions.srt").write_text(tr.to_srt(words), encoding="utf-8")


def _stage_source(directory: Path, source: Source) -> Path:
    """Put the uploaded media in the job folder and return its path there.

    DaVinci Resolve only opens media inside the job folder, and the timeline must name a path that exists there.
    A hard link costs no disk space; a copy is made only when the link cannot be made.
    """
    target = directory / f"source{source.path.suffix.lower()}"
    target.unlink(missing_ok=True)
    original = source.path.resolve()
    try:
        os.link(original, target)
    except OSError:
        shutil.copyfile(original, target)
    return target


def _timeline_files(directory: Path, edl: eo.Edl, source: Source, words: list[eo.Word], name: str, media: Path) -> None:
    """Write the cut as OTIO, FCPXML and EDL. ``media`` is the absolute path of the media the timeline points at."""
    src = timeline_export.ExportSource(
        name, str(media), source.duration_ms, source.width or 1920, source.height or 1080, source.fps, source.has_audio
    )
    caps = [timeline_export.ExportCaption(text, a, b) for a, b, text in tr.cues(words)]
    (directory / "edit.otio").write_text(timeline_export.to_otio(edl, src, caps, name), encoding="utf-8")
    (directory / "edit.fcpxml").write_text(timeline_export.to_fcpxml(edl, src, caps, name), encoding="utf-8")
    (directory / "edit.edl").write_text(timeline_export.to_cmx3600(edl, src, name), encoding="utf-8")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _edited(project: StudioProject, source: Source, max_ms: int) -> tuple[tr.Transcript | None, eo.Edl, list[eo.Word]]:
    edl = project_edl(project, source.duration_ms)
    if max_ms and edl.duration_ms > max_ms:
        raise RenderError(f"The complete cut exceeds the workspace edit export limit of {max_ms // 1000} seconds.")
    transcript = tr.Transcript.from_json(project.transcript) if project.transcript else None
    words = [w for _, w in tr.edited_words(edl, transcript.words)] if transcript else []
    return transcript, edl, words


def _options(ctx: Context, source: Source) -> RenderOptions:
    from video_studio.caption_styles import CaptionStyleSpec

    o = ctx.options
    return RenderOptions(
        aspect=o.get("aspect", "source"),
        caption_style=o.get("caption_style"),
        caption_style_spec=(
            CaptionStyleSpec.model_validate(o["caption_style_spec"]) if o.get("caption_style_spec") else None
        ),
        normalize=o.get("normalize", True),
        center_x=0.5,
        short_side=PUBLISH_SHORT_SIDES[o["resolution"]]
        if ctx.job.kind == "studio_publish" and o.get("resolution")
        else None,
    )


def _finish(ctx: Context, source: Source, summary: dict, name: str) -> dict:
    """Finish the cut in DaVinci Resolve when VS_RESOLVE is on and Resolve works. Otherwise the ffmpeg video stays.

    The result names the finisher that ran (``finisher``) and why ffmpeg ran instead (``finisher_reason``).
    A Resolve video that does not match the ffmpeg render's length and size is not used.
    """
    from video_studio.finisher import finish_render

    if not source.has_video:
        return {"finisher": "ffmpeg", "finisher_reason": "audio only, so there is no picture for DaVinci Resolve"}
    size = (summary["width"], summary["height"])
    preset = Preset(width=size[0], height=size[1], format="mp4", codec="H264")

    def check(path: Path) -> dict:
        facts = verify(path, summary["duration_ms"], True, source.has_audio, size)
        return {"duration_ms": facts["duration_ms"], "size_bytes": facts["size_bytes"]}

    return finish_render(ctx.settings, ctx.dir, ctx.dir / "edit.fcpxml", ctx.dir / name, check=check, preset=preset)


def _render_cut_with_broll(
    ctx: Context, source: Source, edl, words, options: RenderOptions, name: str
) -> tuple[dict, list]:
    def render(selected: RenderOptions) -> dict:
        return render_cut(
            source,
            edl,
            words,
            ctx.dir / name,
            ctx.dir / "work",
            selected,
            ctx.timeout,
            lambda f: ctx.on_progress(0.05 + 0.85 * f, f"rendering {f:.0%}"),
        )

    if not ctx.options.get("broll"):
        return render(options), []
    if not source.has_video:
        raise RenderError("B-roll needs a video project")
    from tempfile import TemporaryDirectory

    from video_studio.studio.visuals import BrollPlacement, prepare, verify_snapshot

    with TemporaryDirectory(prefix="broll-snapshot-", dir=ctx.dir) as directory:
        slots, records = prepare(
            ctx.settings,
            ctx.job.tenant_id,
            [BrollPlacement.model_validate(item) for item in ctx.options["broll"]],
            edl.duration_ms,
            Path(directory),
        )
        summary = render(replace(options, broll_slots=tuple(slots)))
        verify_snapshot(slots, records)
        return summary, records


def run_render(
    ctx: Context,
    *,
    project: StudioProject | None = None,
    source: Source | None = None,
    export_source_dir: Path | None = None,
) -> dict:
    project = project or load_project(ctx.job)
    if ctx.job.kind == "studio_render" and ctx.options.get("named_composition_id"):
        from video_studio.studio.named_render import render_named

        return render_named(ctx, project)
    ctx.stage("read", 0.02, "finding the media")
    source = source or locate(ctx.settings, project)
    if ctx.options.get("soundtrack") and (not source.has_video or not source.has_audio):
        raise RenderError("a soundtrack needs a video with an audio track")
    cleanup_source_sha = None
    if project.source_job_id:
        with session_scope() as db:
            source_job = db.get(Job, project.source_job_id)
            if source_job and source_job.kind == "studio_cleanup":
                cleanup_source_sha = (source_job.result or {}).get("sha256")
        if cleanup_source_sha and _sha256(source.path) != cleanup_source_sha:
            raise RenderError("the cleaned audio source changed before the render")
    transcript, edl, words = _edited(project, source, ctx.max_output_ms)
    options = _options(ctx, source)
    if options.caption_style and transcript is None:
        raise RenderError("captions need a transcript; transcribe the project first")
    if options.aspect == "9:16" and not source.has_video:
        raise RenderError("an audio file has no picture to make vertical")
    if source.has_video and options.aspect == "9:16":
        from video_studio.caption_pipeline import subject_center

        options = RenderOptions(
            **{
                **options.__dict__,
                "center_x": subject_center(source.path, source.container, source.duration_ms, ctx.timeout),
            }
        )
    ctx.stage("render", 0.05, "rendering")
    name = "output.mp4" if source.has_video else "output.m4a"
    ctx.dir.mkdir(parents=True, exist_ok=True)
    summary, broll_records = _render_cut_with_broll(ctx, source, edl, words, options, name)
    if cleanup_source_sha and _sha256(source.path) != cleanup_source_sha:
        raise RenderError("the cleaned audio source changed during the render")
    ctx.on_progress(0.95, "writing the edit files")
    if transcript is not None:
        write_transcript_files(ctx.dir, transcript, edl)
        _caption_file(ctx.dir, words)
    media = _stage_source(ctx.dir, source)
    _timeline_files(ctx.dir, edl, source, words, project.name, media)
    from video_studio.finisher import FULL_LENGTH_MS, finish_master

    full_length = source.has_video and summary["duration_ms"] > FULL_LENGTH_MS
    if full_length:
        # Finishing follows the optional soundtrack mix below.
        finish = {}
    elif options.caption_style_spec or broll_records:
        # The Resolve timeline omits the approved caption raster and B-roll composition.
        finish = {"finisher": "ffmpeg", "finisher_reason": "preserving the approved caption and B-roll composition"}
    else:
        finish = _finish(ctx, source, summary, name)
    soundtrack_result = None
    soundtrack_facts = None
    if ctx.options.get("soundtrack"):
        from video_studio.studio.soundtrack import Soundtrack, mix

        ctx.stage("soundtrack", 0.95, "mixing the selected music and sound cues")
        soundtrack_result, soundtrack_facts = mix(
            ctx.dir / name,
            ctx.settings,
            Soundtrack.model_validate(ctx.options["soundtrack"]),
            summary["duration_ms"],
            summary["width"],
            summary["height"],
            ctx.timeout,
        )
        ctx.stage("soundtrack", 0.97, "checking the mixed soundtrack")
    if full_length:
        finish = finish_master(ctx.settings, ctx.dir / name, summary["duration_ms"])
        summary["size_bytes"] = (ctx.dir / name).stat().st_size
    if export_source_dir is not None:
        # The finisher used the attempt-local source. Saved editor exports use its published path.
        _timeline_files(ctx.dir, edl, source, words, project.name, export_source_dir / media.name)
    (ctx.dir / "cut.json").write_text(json.dumps(edl.to_json(), indent=2), encoding="utf-8")
    from video_studio.studio.editing_workflow import digest

    summary.update(
        {
            **finish,
            "kind": "studio_render",
            "project_id": str(project.id),
            "sha256": _sha256(ctx.dir / name),
            "file": name,
            "words": len(words),
            "cuts": max(0, len(edl.segments) - 1),
            "removed_ms": edl.removed_ms,
            "aspect": options.aspect,
            "captions": options.caption_style,
            "editing_look_sha256": ctx.options.get("editing_look_sha256"),
            "caption_style_spec_sha256": (
                digest(options.caption_style_spec.model_dump(mode="json")) if options.caption_style_spec else None
            ),
            "cleanup_source_sha256": cleanup_source_sha,
            "audio_effects": soundtrack_result,
            "broll": broll_records,
            "usage": [meter.charge("media_minutes", meter.minutes(edl.duration_ms)), meter.charge("renders", 1)],
        }
    )
    if soundtrack_facts:
        summary.update(soundtrack_facts)
    return summary


# ---------- clips ----------


def run_clips(ctx: Context) -> dict:
    from video_studio.clips import find_clips
    from video_studio.longvideo import segments_from_words

    project = load_project(ctx.job)
    ctx.stage("read", 0.02, "finding the media")
    source = locate(ctx.settings, project)
    if not source.has_video:
        raise RenderError("clips are vertical videos; this project is audio only")
    transcript, edl, words = _edited(project, source, 0)
    if transcript is None or not words:
        raise RenderError("finding clips needs a transcript; transcribe the project first")
    o = ctx.options
    count = min(int(o.get("count", 3)), ctx.settings.studio_max_clips)
    found = find_clips(
        segments_from_words([(w.text, w.start_ms, w.end_ms) for w in words]),
        min_s=int(o.get("min_seconds", 20)),
        max_s=int(o.get("max_seconds", 60)),
        count=count,
    )
    if not found:
        raise RenderError("no part of this media is long enough and complete enough to make a clip")
    from video_studio.caption_pipeline import subject_center

    center = subject_center(source.path, source.container, source.duration_ms, ctx.timeout)
    style = o.get("caption_style")
    out: list[dict] = []
    total_ms = 0
    for n, clip in enumerate(found, 1):
        ctx.stage("clip", 0.05 + 0.9 * (n - 1) / len(found), f"clip {n} of {len(found)}")
        piece = textedit.slice_edl(edl, clip.start_ms, clip.end_ms)
        clip_words = [w for _, w in tr.edited_words(piece, transcript.words)]
        name = f"clip-{n}.mp4"
        made = render_cut(
            source,
            piece,
            clip_words,
            ctx.dir / name,
            ctx.dir / "work" / f"clip{n}",
            RenderOptions(aspect="9:16", caption_style=style, normalize=True, center_x=center),
            ctx.timeout,
            lambda f, n=n: ctx.on_progress(0.05 + 0.9 * (n - 1 + f) / len(found), f"clip {n} of {len(found)}"),
        )
        total_ms += made["duration_ms"]
        out.append(
            {
                "file": name,
                "start_ms": clip.start_ms,
                "end_ms": clip.end_ms,
                "duration_ms": made["duration_ms"],
                "score": round(clip.score, 3),
                "reasons": list(clip.reasons),
                "text": clip.text[:300],
            }
        )
    (ctx.dir / "clips.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
    return {
        "kind": "studio_clips",
        "project_id": str(project.id),
        "clips": out,
        "duration_ms": total_ms,
        "usage": [meter.charge("media_minutes", meter.minutes(total_ms)), meter.charge("renders", len(out))],
    }


# ---------- audio ----------


def _decode_audio(source: Source, wav: Path, timeout: int) -> Path:
    """The source's sound as a 48 kHz stereo WAV, read with the demuxer forced and no network access."""
    wav.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        _ffmpeg(), "-hide_banner", "-y", "-protocol_whitelist", "file", "-f", source.container,
        "-t", f"{source.duration_ms / 1000:.3f}", "-i", str(source.path), "-vn", "-ac", "2", "-ar", "48000",
        "-c:a", "pcm_s16le", str(wav),
    ]  # fmt: skip
    try:
        done = run_bounded(cmd, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise RenderError(f"ffmpeg timed out after {timeout}s") from exc
    except OutputLimitExceeded as exc:
        raise RenderError(f"ffmpeg {exc.stream} exceeded {exc.limit_bytes} byte limit") from exc
    if done.returncode != 0:
        raise RenderError(done.stderr.decode(errors="replace")[-2000:])
    return wav


def _mux(source: Source, audio: Path, out: Path, timeout: int, hold: tuple[int, int, int] | None = None) -> Path:
    """New sound under the source's picture. With `hold` = (start_ms, end_ms, new_length_ms) the picture of that stretch
    is held on its last frame, or cut short, to last as long as the new sound."""
    if not source.has_video:
        cmd = [_ffmpeg(), "-hide_banner", "-y", "-i", str(audio), "-c:a", "aac", "-b:a", "160k", "-f", "ipod", str(out)]
    else:
        graph = None
        cmd = [
            _ffmpeg(),
            "-hide_banner",
            "-y",
            "-protocol_whitelist",
            "file",
            "-f",
            source.container,
            "-i",
            str(source.path),
            "-i",
            str(audio),
        ]
        if hold is None:
            codec = (
                ["-c:v", "copy"]
                if source.video_codec == "h264"
                else ["-c:v", "libx264", "-crf", "18", "-pix_fmt", "yuv420p"]
            )
            cmd += ["-map", "0:v:0", "-map", "1:a:0", *codec, "-shortest"]
        else:
            a, b, new = (x / 1000 for x in hold)
            if new >= b - a:
                pad = f"tpad=stop_mode=clone:stop_duration={new - (b - a):.3f}"
                middle = f"[0:v]trim=start={a:.3f}:end={b:.3f},setpts=PTS-STARTPTS,{pad}[m]"
            else:
                middle = f"[0:v]trim=start={a:.3f}:end={a + new:.3f},setpts=PTS-STARTPTS[m]"
            graph = ";".join(
                [
                    f"[0:v]trim=end={a:.3f},setpts=PTS-STARTPTS[h]",
                    middle,
                    f"[0:v]trim=start={b:.3f},setpts=PTS-STARTPTS[t]",
                    "[h][m][t]concat=n=3:v=1:a=0,format=yuv420p[vout]",
                ]
            )
            cmd += [
                "-filter_complex",
                graph,
                "-map",
                "[vout]",
                "-map",
                "1:a:0",
                "-c:v",
                "libx264",
                "-crf",
                "18",
                "-shortest",
            ]
        cmd += ["-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out)]
    try:
        done = run_bounded(cmd, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise RenderError(f"ffmpeg timed out after {timeout}s") from exc
    except OutputLimitExceeded as exc:
        raise RenderError(f"ffmpeg {exc.stream} exceeded {exc.limit_bytes} byte limit") from exc
    if done.returncode != 0:
        raise RenderError(done.stderr.decode(errors="replace")[-2000:])
    return out


def run_cleanup(ctx: Context) -> dict:
    project = load_project(ctx.job)
    ctx.stage("read", 0.03, "finding the media")
    source = locate(ctx.settings, project)
    work = ctx.dir / "work"
    wav = _decode_audio(source, work / "audio.wav", ctx.timeout)
    ctx.stage("cleanup", 0.2, "cleaning the sound")
    o = ctx.options
    report = audio_fx.cleanup_audio(
        wav,
        work / "clean.wav",
        denoise=o.get("denoise", True),
        eq=o.get("eq", True),
        target_lufs=float(o.get("target_lufs", -16.0)),
        timeout=ctx.timeout,
    )
    ctx.stage("mux", 0.8, "putting it back under the picture")
    name = "output.mp4" if source.has_video else "output.m4a"
    out = _mux(source, work / "clean.wav", ctx.dir / name, ctx.timeout)
    transcript = tr.Transcript.from_json(project.transcript) if project.transcript else None
    edl = eo.Edl.from_json(project.edl) if project.edl else None
    child = derive_project(ctx.job, project, f"{project.name} (clean sound)", transcript, edl, source.duration_ms)
    return {
        "kind": "studio_cleanup",
        "project_id": str(child),
        "parent_project_id": str(project.id),
        "file": name,
        "sha256": _sha256(out),
        "duration_ms": audio_fx.duration_ms(out),
        "size_bytes": out.stat().st_size,
        "loudness_before": report.before.__dict__,
        "loudness_after": report.after.__dict__,
        "filters": report.filters,
        "usage": [meter.charge("media_minutes", meter.minutes(source.duration_ms)), meter.charge("renders", 1)],
    }


def synthesize(ctx: Context, text: str, voice: str | None, speed: float | None, out: Path) -> Path:
    from video_studio import voice_cloning
    from video_studio.pipeline import build_providers
    from video_studio.voicebox import PREFIX, tts_for_job

    if voice and voice.startswith(PREFIX):
        tts = tts_for_job(ctx.settings, ctx.job.tenant_id, voice, speed)
    elif voice and voice.startswith(voice_cloning.CUSTOM_PREFIX):
        tts = voice_cloning.tts_for_job(ctx.settings, ctx.job.tenant_id, voice, speed)
    else:
        tts = build_providers(ctx.settings, None, voice=voice, speed=speed, tenant_id=ctx.job.tenant_id).tts
    return tts.synthesize(text, out)


def run_revoice(ctx: Context) -> dict:
    project = load_project(ctx.job)
    o = ctx.options
    ctx.stage("read", 0.03, "finding the media")
    source = locate(ctx.settings, project)
    transcript = project_transcript(project)
    first, last, text = int(o["from_word"]), int(o["to_word"]), " ".join(str(o["text"]).split())
    if last >= len(transcript.words) or first > last:
        raise RenderError(
            f"the project has words 0 to {len(transcript.words) - 1}; {first} to {last} is not among them"
        )
    voice = o.get("voice") or project.tts_voice
    if not voice:
        raise RenderError("name a voice: this media has no text-to-speech voice of its own (a recording of a person)")
    work = ctx.dir / "work"
    wav = _decode_audio(source, work / "audio.wav", ctx.timeout)
    start, end = transcript.words[first].start_ms, transcript.words[last].end_ms
    ctx.stage("speak", 0.3, "speaking the new phrase")
    spoken = synthesize(ctx, text, voice, o.get("speed"), work / "spoken.wav")
    ctx.stage("splice", 0.6, "joining it in")
    report = audio_fx.splice_phrase(wav, work / "spliced.wav", start_ms=start, end_ms=end, replacement=spoken)
    ctx.stage("mux", 0.8, "putting it under the picture")
    name = "output.mp4" if source.has_video else "output.m4a"
    out = _mux(
        source,
        work / "spliced.wav",
        ctx.dir / name,
        ctx.timeout,
        (start, end, report.replacement_ms) if source.has_video else None,
    )
    new_len = report.replacement_ms
    old = [(w.text, w.start_ms, w.end_ms) for w in transcript.words]
    kept = audio_fx.shift_after(old, start, end, report.delta_ms)
    tokens = text.split()
    weights = [max(1, len(t)) for t in tokens]
    cursor, spoken_words = start, []
    for token, weight in zip(tokens, weights, strict=True):
        span = round(new_len * weight / sum(weights))
        spoken_words.append((token, cursor, cursor + max(1, span)))
        cursor += span
    merged = sorted([*kept, *spoken_words], key=lambda w: w[1])
    new_transcript = tr.Transcript(tuple(eo.Word(*w) for w in merged), transcript.language, transcript.model)
    old_edl = project_edl(project, source.duration_ms)
    new_duration = audio_fx.duration_ms(out)
    new_edl = textedit.remap_after_splice(old_edl, start, end, new_len, new_duration) if project.edl else None
    child = derive_project(ctx.job, project, f"{project.name} (re-voiced)", new_transcript, new_edl, new_duration)
    return {
        "kind": "studio_revoice",
        "project_id": str(child),
        "parent_project_id": str(project.id),
        "file": name,
        "duration_ms": new_duration,
        "size_bytes": out.stat().st_size,
        "delta_ms": report.delta_ms,
        "voice": voice,
        "video_held": bool(source.has_video and report.delta_ms != 0),
        "usage": [
            meter.charge("tts_chars", len(text)),
            meter.charge("media_minutes", meter.minutes(source.duration_ms)),
            meter.charge("renders", 1),
        ],
    }


# ---------- animated video ----------


def run_animate(ctx: Context) -> dict:
    from video_studio.studio.animation import AnimationError, AnimationRequest, get_backend

    o = ctx.options
    if ctx.settings.studio_animation == "off":
        raise RenderError("animated videos are not switched on for this server")
    backend = get_backend(ctx.settings.studio_animation)
    ok, reason = backend.available()
    if not ok:
        raise RenderError(f"the animation generator is not ready: {reason}")
    request = AnimationRequest(
        topic=o["topic"],
        format=o.get("format", "short_reflection"),
        aspect=o.get("aspect", "16:9"),
        backend=ctx.settings.studio_animation_render_backend,
    )
    ctx.stage("animate", 0.02, "starting the generator")
    try:
        result = backend.generate(
            request,
            ctx.dir / "animation",
            on_progress=lambda f, m: ctx.on_progress(0.02 + 0.8 * f, m),
            is_cancelled=ctx.is_cancelled,
            timeout_s=ctx.settings.studio_animation_timeout_s,
        )
    except AnimationError as exc:
        if ctx.is_cancelled():
            raise Cancelled("animate") from exc
        raise ProviderError(str(exc), retryable=bool(getattr(exc, "retryable", False))) from exc
    import shutil

    shutil.copyfile(result.video, ctx.dir / "output.mp4")
    spec = None
    if result.spec_path and result.spec_path.is_file():
        shutil.copyfile(result.spec_path, ctx.dir / "production.json")
        spec = json.loads((ctx.dir / "production.json").read_text())
    if result.captions_path and result.captions_path.is_file():
        shutil.copyfile(result.captions_path, ctx.dir / "captions.srt")
    shutil.rmtree(ctx.dir / "animation", ignore_errors=True)
    from video_studio.finisher import finish_master

    finish = finish_master(ctx.settings, ctx.dir / "output.mp4", result.duration_ms)
    source = Source(ctx.dir / "output.mp4", "mov", True, True, result.duration_ms, 0, 0, 24.0)
    voice = ((spec or {}).get("voice") or {}).get("voice") if isinstance(spec, dict) else None
    with session_scope() as db:
        taken = set(db.scalars(select(StudioProject.name).where(StudioProject.tenant_id == ctx.job.tenant_id)))
        from video_studio.studio.sources import new_name

        project = StudioProject(
            tenant_id=ctx.job.tenant_id,
            name=new_name(str(o.get("name") or o["topic"])[:200], taken),
            folder=o.get("folder", "/"),
            kind="animated",
            source_job_id=ctx.job.id,
            duration_ms=result.duration_ms,
            spec=spec,
            tts_voice=str(voice)[:80] if voice else None,
        )
        db.add(project)
        db.flush()
        project_id = project.id
    ctx.stage("transcribe", 0.85, "writing the transcript")
    transcript = transcribe_source(ctx, source, ctx.dir / "work", (0.85, 0.98))
    write_transcript_files(ctx.dir, transcript)
    with session_scope() as db:
        row = db.get(StudioProject, project_id)
        row.transcript = transcript.to_json()
    minutes = meter.minutes(result.duration_ms)
    return {
        **finish,
        "kind": "studio_animate",
        "project_id": str(project_id),
        "duration_ms": result.duration_ms,
        "images": result.images_generated,
        "size_bytes": (ctx.dir / "output.mp4").stat().st_size,
        "words": len(transcript.words),
        "backend": backend.name,
        "usage": [
            meter.charge("animated_minutes", minutes),
            meter.charge("images", result.images_generated),
            meter.charge("renders", 1),
            meter.charge("media_minutes", minutes),
        ],
    }


# ---------- import from a link ----------

MAX_REDIRECTS = 3
# Tests replace this with an httpx.MockTransport; production leaves it None.
fetch_transport = None


def _import_trace(event: str, fields: dict) -> None:
    # HTTP Core debug traces would otherwise include redirect Location headers and raw transport exceptions.
    if event.endswith("receive_response_headers.complete"):
        fields["return_value"] = None
    elif "exception" in fields:
        fields["exception"] = type(fields["exception"]).__name__


# Storage propagation has no specified duration in the partner contract. Use the ordinary persisted
# job retry budget and broker backoff, with a wall-clock limit even after a lost broker message.
_PARTNER_STORAGE_WINDOW = timedelta(minutes=30)
_PARTNER_WAIT_STAGE = "awaiting_partner_source"


class _PartnerSourcePending(RenderError):
    pass


def _get(url: str, dest: Path, max_bytes: int, redirects: int = 0, *, partner_id: uuid.UUID | None = None) -> str:
    """Download `url` to `dest` over the address netguard checked (the name is looked up once, so a second answer cannot
    point it inward), following at most MAX_REDIRECTS and checking each hop. Returns the final URL."""
    from contextlib import closing
    from urllib.parse import urljoin, urlsplit, urlunsplit

    import httpx

    from video_studio.providers import netguard

    headers = {"Accept-Encoding": "identity"}
    if partner_id is not None:
        from video_studio.studio.partner_hosts import allows_source

        if not allows_source(partner_id, url):
            raise RenderError("the partner source host is unavailable")
        headers["User-Agent"] = "Descriptbot/1.0 (Video Studio)"
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username is not None or parts.password is not None:
        raise RenderError("only public https links without embedded credentials can be imported")
    port = parts.port or 443
    try:
        ip = netguard.public_addresses(parts.hostname, port)[0]
    except ProviderError as exc:
        raise RenderError(f"cannot import that link: {exc}") from exc
    netloc = f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}"
    target = urlunsplit(("https", netloc, parts.path or "/", parts.query, ""))
    # Use the transport directly so HTTPX client logging and automatic client spans never record a signed URL.
    request = httpx.Request(
        "GET",
        target,
        headers={**headers, "Host": parts.netloc},
        extensions={"sni_hostname": parts.hostname, "timeout": httpx.Timeout(30).as_dict(), "trace": _import_trace},
    )
    with fetch_transport or httpx.HTTPTransport(trust_env=False) as transport:
        with closing(transport.handle_request(request)) as resp:
            if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
                if redirects >= MAX_REDIRECTS:
                    raise RenderError("the link redirects too many times")
                return _get(
                    urljoin(url, resp.headers["location"]), dest, max_bytes, redirects + 1, partner_id=partner_id
                )
            if partner_id is not None and resp.status_code == 404:
                raise _PartnerSourcePending("the partner media file is not available yet")
            if resp.status_code != 200:
                raise RenderError(f"the link answered {resp.status_code}")
            length = resp.headers.get("content-length")
            if length is not None and (not length.isascii() or not length.isdecimal() or len(length) > 20):
                raise RenderError("the media source returned an invalid content length")
            size = int(length or 0)
            if size > max_bytes:
                raise RenderError(f"the file is {size} bytes; this plan accepts {max_bytes}")
            written = 0
            with dest.open("wb") as out:
                for block in resp.iter_bytes(1 << 20):
                    written += len(block)
                    if written > max_bytes:
                        raise RenderError(f"the file is over {max_bytes} bytes, the most this plan accepts")
                    out.write(block)
    return url


def _import_summary(project_id: uuid.UUID, upload_id: uuid.UUID, size: int, media_ms: int) -> dict:
    return {
        "kind": "studio_import",
        "project_id": str(project_id),
        "upload_id": str(upload_id),
        "size_bytes": size,
        "media_ms": media_ms,
        "usage": [meter.charge("media_minutes", meter.minutes(media_ms))],
    }


def run_import(ctx: Context) -> dict:
    from tempfile import TemporaryDirectory

    from video_studio.studio.import_reservation import attached_source, transcription_project

    with session_scope() as db:
        existing = attached_source(db, ctx.job)
    if "_direct_artifact" in ctx.options and (existing is None or existing[1] != ctx.job.source_upload_id):
        raise RenderError("the direct import source is no longer attached to this project")
    work = ctx.dir / "work"
    work.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="import-", dir=work) as attempt_dir:
        private = Path(attempt_dir)
        summary = _import_summary(*existing) if existing else _download_import(ctx, private / "download")
        if ctx.options.get("_transcribe_import"):
            upload_id = uuid.UUID(summary["upload_id"])
            with session_scope() as db:
                project = transcription_project(db, ctx.job, upload_id)
            if project.transcript is None:
                source = locate(ctx.settings, project)
                transcript = transcribe_source(ctx, source, private, (0.65, 0.96))
                with session_scope() as db:
                    project = transcription_project(db, ctx.job, upload_id)
                    if project.transcript is None:
                        project.transcript = transcript.to_json()
        return summary


def _download_import(ctx: Context, got: Path) -> dict:
    from video_studio import upload_api
    from video_studio.db import Upload, UploadStatus
    from video_studio.ingest import UploadRejected, check_extension, finalize, is_audio, part_path
    from video_studio.studio.import_reservation import RESERVATION, publish_verified
    from video_studio.studio.import_source import filename, source_url
    from video_studio.studio_api import ProjectCreate, make_project

    o = ctx.options
    url = source_url(ctx.job.tenant_id, o)
    name = filename(o, url)
    try:
        check_extension(name)
    except UploadRejected as exc:
        raise RenderError(f"{exc} (give `filename` with the right extension if the link has none)") from exc
    with session_scope() as db:
        plan = upload_api._plan(db, ctx.job.tenant_id)
    limit = upload_api.max_bytes(plan, name)
    deadline = ctx.job.started_at + _PARTNER_STORAGE_WINDOW if "_partner_drive" in o else None
    if deadline and ctx.job.stage == _PARTNER_WAIT_STAGE and utcnow() >= deadline:
        raise RenderError("the partner media file was not available before the import timed out")
    ctx.stage("download", 0.05, "downloading")
    try:
        if "_partner_drive" in o:
            _get(url, got, limit, partner_id=uuid.UUID(o["_partner_drive"]))
        else:
            _get(url, got, limit)
    except _PartnerSourcePending as exc:
        ctx.stage(_PARTNER_WAIT_STAGE, 0.05, "waiting for the partner media file")
        if utcnow() >= deadline:
            raise RenderError("the partner media file was not available before the import timed out") from None
        raise ProviderError(str(exc), retryable=True) from None
    except (RenderError, ProviderError):
        raise
    except Exception:
        # Transport exceptions can contain the complete signed request or redirect URL.
        raise RenderError("the media download failed") from None
    size = got.stat().st_size
    if size == 0:
        raise RenderError("the link gave an empty file")
    ctx.stage("check", 0.6, "checking the file")
    if RESERVATION in o:
        verified = got.with_name("verified")
        try:
            media, sha = finalize(
                got,
                verified,
                upload_api.max_seconds(plan, name),
                audio=is_audio(name),
                audio_filename=name,
                require_single_aac="_partner_drive" in o and Path(name).suffix.lower() == ".m4a",
            )
        except UploadRejected as exc:
            raise RenderError(f"the file was refused: {exc}") from exc
        return _import_summary(*publish_verified(ctx.job, ctx.settings, name, verified, media, sha, size))

    # A native job submitted before reservations existed creates its project after upload completion.
    with session_scope() as db:
        upload = Upload(
            tenant_id=ctx.job.tenant_id,
            filename=name,
            size_bytes=size,
            received_bytes=size,
            status=UploadStatus.PENDING,
        )
        db.add(upload)
        db.flush()
        upload_id = upload.id
    part = part_path(ctx.settings.data_dir, ctx.job.tenant_id, upload_id)
    part.parent.mkdir(parents=True, exist_ok=True)
    got.replace(part)
    with session_scope() as db:
        try:
            upload_api.complete_upload(upload_id, ctx.job.tenant_id, db)
        except Exception as exc:
            detail = getattr(exc, "detail", None) or str(exc)
            raise RenderError(f"the file was refused: {detail}") from exc
        project = make_project(
            db,
            ctx.job.tenant_id,
            ProjectCreate(upload_id=upload_id, name=o.get("name"), folder=o.get("folder", "/")),
        )
        project_id, upload_id, media_ms = project.id, project.upload_id, project.duration_ms or 0
    return _import_summary(project_id, upload_id, size, media_ms)


def run_editing_stage(ctx: Context) -> dict:
    """Execute an editing stage using the same retry and cancellation machinery as Studio jobs."""
    from fastapi import HTTPException
    from pydantic import TypeAdapter, ValidationError

    from video_studio import studio_workflow_api
    from video_studio.studio.editing_workflow import StageInput

    ctx.stage("editing_stage", 0.02, "checking the project's editing stage")
    try:
        body = TypeAdapter(StageInput).validate_python(ctx.options.get("stage"))
        project_id = uuid.UUID(ctx.options["project_id"])
        with session_scope() as db:
            result = studio_workflow_api.record_stage(
                project_id, body, ctx.job.tenant_id, db, f"job:{ctx.job.id}", ctx.is_cancelled
            )
    except (HTTPException, ValidationError, ValueError, KeyError) as exc:
        detail = exc.detail if isinstance(exc, HTTPException) else "invalid editing-stage request"
        raise RenderError(str(detail)) from exc
    stage = next(item for item in result.stages if item.stage == body.stage)
    return {
        "kind": "studio_editing_stage",
        "project_id": str(project_id),
        "workflow_id": str(result.id),
        "workflow_revision": result.revision,
        "stage": body.stage,
        "artifact_sha256": stage.record["sha256"] if stage.record else None,
        "state": stage.state,
        "usage": [],
    }


def run_agent_edit(ctx: Context) -> dict:
    from video_studio.studio.agent_job import run_agent_job

    return run_agent_job(ctx)


def run_private_publish(ctx: Context) -> dict:
    from video_studio.descript_publish_worker import render

    return render(ctx)


def run_creative(ctx: Context) -> dict:
    from video_studio.creative_render_job import run

    return run(ctx)


def _run_film(ctx: Context) -> dict:
    from video_studio.film_jobs import FILM_RUNNERS

    ctx.dir.mkdir(parents=True, exist_ok=True)
    return FILM_RUNNERS[ctx.job.kind](ctx)


def run_tool(ctx: Context) -> dict:
    from video_studio.tools_api import run_tool_context

    return run_tool_context(ctx)


def run_auto_reframe(ctx: Context) -> dict:
    from video_studio.reframe_api import run_reframe_context

    return run_reframe_context(ctx)


def run_timeline_render(ctx: Context) -> dict:
    from video_studio.render_spec_job import run

    return run(ctx)


def run_audio_polish_normalize(ctx: Context) -> dict:
    from video_studio.audio_polish_api import run_audio_polish_normalize as _run

    return _run(ctx)


def run_audio_polish_denoise(ctx: Context) -> dict:
    from video_studio.audio_polish_api import run_audio_polish_denoise as _run

    return _run(ctx)


def run_audio_polish_waveform(ctx: Context) -> dict:
    from video_studio.audio_polish_api import run_audio_polish_waveform as _run

    return _run(ctx)


def run_link_import_job(ctx: Context) -> dict:
    from video_studio.link_import import run_link_import as _run

    return _run(ctx)


RUNNERS = {
    CREATIVE_RENDER_KIND: run_creative,
    TIMELINE_RENDER_KIND: run_timeline_render,
    "audio_polish_normalize": run_audio_polish_normalize,
    "audio_polish_denoise": run_audio_polish_denoise,
    "audio_polish_waveform": run_audio_polish_waveform,
    "link_import": run_link_import_job,
    "studio_publish": run_private_publish,
    "studio_agent_edit": run_agent_edit,
    "studio_import": run_import,
    "studio_transcribe": run_transcribe,
    "studio_render": run_render,
    "studio_clips": run_clips,
    "studio_cleanup": run_cleanup,
    "studio_revoice": run_revoice,
    "studio_animate": run_animate,
    "studio_editing_stage": run_editing_stage,
    "film_ideas": _run_film,
    "film_plan": _run_film,
    "film_render": _run_film,
    "film_fix": _run_film,
    "film_export": _run_film,
    "film_thumbnails": _run_film,
    "film_titles": _run_film,
    "film_style_test": _run_film,
    "film_shot_preview": _run_film,
    "film_shot_render": _run_film,
    "tool_run": run_tool,
    "auto_reframe": run_auto_reframe,
}


def run(ctx: Context) -> dict:
    """Run the job's kind and write its usage. Raises RenderError or ProviderError when it fails."""
    runner = RUNNERS.get(ctx.job.kind)
    if runner is None:
        raise RenderError(f"unknown job kind {ctx.job.kind!r}")
    summary = runner(ctx)
    if ctx.job.kind in {"studio_publish", CREATIVE_RENDER_KIND, TIMELINE_RENDER_KIND} or (
        ctx.job.kind == "studio_render" and ctx.options.get("named_composition_id")
    ):
        return summary  # The publication and its charges commit together after artifact storage.
    charges = summary.pop("usage", [])
    project_id = summary.get("project_id")
    with session_scope() as db:
        pid = uuid.UUID(project_id) if project_id else None
        if pid is not None and db.get(StudioProject, pid) is None:
            pid = None
        if ctx.options.get("_transcribe_import"):
            from video_studio.studio.import_reservation import transcription_project

            transcription_project(db, ctx.job, uuid.UUID(summary["upload_id"]))
        meter.record(db, ctx.job.tenant_id, charges, ctx.job.id, pid)
    summary["charged"] = charges
    ctx.on_progress(1.0, "done")
    return summary


def record_edit(
    db,
    project: StudioProject,
    label: str,
    actor: str,
    ops: list[dict],
    before: eo.Edl | None,
    after: eo.Edl,
    diff: dict,
) -> StudioEdit:
    """Save a change to a project's cut with the cut before and after, so it can be undone."""
    from sqlalchemy import func

    seq = (db.scalar(select(func.max(StudioEdit.seq)).where(StudioEdit.project_id == project.id)) or 0) + 1
    row = StudioEdit(
        project_id=project.id,
        tenant_id=project.tenant_id,
        seq=seq,
        label=label[:200],
        actor=actor,
        ops=ops,
        edl_before=before.to_json() if before else None,
        edl_after=after.to_json(),
        diff=diff,
        created_at=utcnow(),
    )
    db.add(row)
    project.edl = after.to_json()
    return row
