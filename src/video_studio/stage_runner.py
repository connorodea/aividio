"""Single-stage execution, legacy job-type mapping, and file-verified pipeline resume (G21).

Maps legacy Aividio job types (`script_only`, `tts_only`, `video_only`, `thumbnail_only`,
`upload_only`, `clip_from_source`, `full_pipeline`) to explicit Video Studio production stages,
persists atomic checkpoints with SHA-256 artifact digests after every stage, and resumes
failed runs safely without repeating completed work or crossing job/channel boundaries.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from video_studio.path_guard import PathGuardError, require_regular_file, require_safe_slug

CHECKPOINT_FILENAME = "stage_checkpoint.json"


class StageExecutionError(RuntimeError):
    """Raised when a production stage fails; carries the stage name and underlying error."""

    def __init__(self, stage: str, original: Exception) -> None:
        self.stage = stage
        self.original = original
        super().__init__(f"Production stage {stage!r} failed: {original}")


class StageCheckpointError(ValueError):
    """Raised when a saved checkpoint is missing, tampered, or belongs to a different job/channel."""


class StageApprovalError(PermissionError):
    """Raised when an upload/release stage is invoked without explicit release approval."""


@dataclass(frozen=True)
class StagePlan:
    job_type: str
    stages: tuple[str, ...]
    director_stages: tuple[str, ...]
    description: str
    upload_only: bool = False
    requires_approval: bool = False
    private_only: bool = False


# Explicit mapping from legacy Aividio JobType values to Video Studio stage sequences.
LEGACY_JOB_TYPE_MAP: dict[str, StagePlan] = {
    "full_pipeline": StagePlan(
        job_type="full_pipeline",
        stages=("script", "narration", "captions", "music", "media", "timeline", "render", "thumbnail"),
        director_stages=(
            "brief",
            "research",
            "angle",
            "outline",
            "script",
            "critic",
            "verify",
            "shots",
            "assets",
            "vision",
            "voice",
            "timing",
            "assembly",
            "final_qa",
            "publish",
        ),
        description="Full topic-to-video render without automatic public upload.",
    ),
    "script_only": StagePlan(
        job_type="script_only",
        stages=("script",),
        director_stages=("brief", "research", "angle", "outline", "script", "critic", "verify"),
        description="Generate and validate the script artifact only.",
    ),
    "tts_only": StagePlan(
        job_type="tts_only",
        stages=("narration",),
        director_stages=("voice",),
        description="Synthesize narration audio from an existing saved script.",
    ),
    "video_only": StagePlan(
        job_type="video_only",
        stages=("media", "timeline", "render"),
        director_stages=("shots", "assets", "vision", "assembly", "final_qa"),
        description="Source visuals, build timeline, and render MP4 from saved script and narration.",
    ),
    "thumbnail_only": StagePlan(
        job_type="thumbnail_only",
        stages=("thumbnail",),
        director_stages=("publish",),
        description="Generate thumbnail artwork from saved script/render metadata.",
    ),
    "upload_only": StagePlan(
        job_type="upload_only",
        stages=("upload",),
        director_stages=("publish",),
        description="Upload an existing verified render (private by default, explicit release approval required).",
        upload_only=True,
        requires_approval=True,
        private_only=True,
    ),
    "clip_from_source": StagePlan(
        job_type="clip_from_source",
        stages=("clip_source",),
        director_stages=(),
        description="Extract highlight Shorts clips from an existing owned source video.",
    ),
}

# Prerequisite artifact keys required before running a downstream stage standalone or on resume.
STAGE_PREREQUISITES: dict[str, tuple[str, ...]] = {
    "narration": ("script_path",),
    "captions": ("narration_path",),
    "media": ("script_path",),
    "timeline": ("script_path", "narration_path"),
    "render": ("timeline_path",),
    "upload": ("video_path",),
    "clip_source": ("clip_source_path",),
}


def resolve_job_type_plan(job_type: str) -> StagePlan:
    """Resolve a legacy Aividio or Video Studio job type to an explicit `StagePlan`."""
    key = (job_type or "").strip().lower()
    plan = LEGACY_JOB_TYPE_MAP.get(key)
    if plan is None:
        valid = ", ".join(sorted(LEGACY_JOB_TYPE_MAP))
        raise ValueError(f"unknown job_type {job_type!r}; supported: {valid}")
    return plan


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class StageContext:
    """Mutable stage execution state persisted atomically after every stage."""

    job_id: str
    work_dir: Path
    topic: str = ""
    channel_id: str | None = None
    artifacts: dict[str, str] = field(default_factory=dict)  # artifact_key -> relative or absolute path
    artifact_digests: dict[str, str] = field(default_factory=dict)  # artifact_key -> sha256
    metadata: dict[str, Any] = field(default_factory=dict)
    completed_stages: list[str] = field(default_factory=list)
    current_stage: str = ""
    failed_stage: str | None = None
    error_detail: str | None = None
    upload_approved: bool = False
    upload_privacy: str = "private"

    def checkpoint_path(self) -> Path:
        return Path(self.work_dir) / CHECKPOINT_FILENAME

    def record_artifact(self, key: str, path: Path) -> Path:
        try:
            safe_key = require_safe_slug(key, label="artifact key")
            resolved = require_regular_file(
                path, allowed_root=self.work_dir, allow_empty=True, label=f"artifact {safe_key!r}"
            )
        except PathGuardError as exc:
            raise StageCheckpointError(str(exc)) from exc
        rel = str(resolved.relative_to(Path(self.work_dir).resolve()))
        self.artifacts[safe_key] = rel
        self.artifact_digests[safe_key] = _sha256_file(resolved)
        return resolved

    def artifact_path(self, key: str) -> Path | None:
        raw = self.artifacts.get(key)
        if not raw:
            return None
        p = Path(raw)
        if not p.is_absolute():
            return Path(self.work_dir).resolve() / p
        return p

    def save(self) -> Path:
        target = self.checkpoint_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "job_id": self.job_id,
            "channel_id": self.channel_id,
            "topic": self.topic,
            "artifacts": dict(self.artifacts),
            "artifact_digests": dict(self.artifact_digests),
            "metadata": dict(self.metadata),
            "completed_stages": list(self.completed_stages),
            "current_stage": self.current_stage,
            "failed_stage": self.failed_stage,
            "error_detail": self.error_detail,
        }
        fd, tmp_name = tempfile.mkstemp(prefix=".stage-ckpt-", suffix=".json", dir=target.parent)
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2, sort_keys=True)
                fh.write("\n")
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)
        return target

    def restore(self, *, verify_digests: bool = True) -> None:
        """Load saved checkpoint progress, rejecting cross-job, cross-channel, or tampered files."""
        target = self.checkpoint_path()
        try:
            checked_target = require_regular_file(target, allowed_root=self.work_dir, label="stage checkpoint")
        except PathGuardError as exc:
            raise StageCheckpointError(f"no valid saved checkpoint found at {target}: {exc}") from exc
        try:
            data = json.loads(checked_target.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise StageCheckpointError(f"checkpoint at {target} is unreadable") from exc

        if data.get("job_id") != self.job_id:
            raise StageCheckpointError("checkpoint belongs to a different job_id")
        if data.get("channel_id") not in (None, self.channel_id):
            raise StageCheckpointError("checkpoint belongs to a different channel_id")

        saved_artifacts = data.get("artifacts") or {}
        saved_digests = data.get("artifact_digests") or {}
        if not isinstance(saved_artifacts, dict) or not isinstance(saved_digests, dict):
            raise StageCheckpointError("checkpoint artifacts metadata is malformed")
        work_root = Path(self.work_dir).resolve()
        normalized_artifacts: dict[str, str] = {}
        normalized_digests: dict[str, str] = {}
        for key, raw_path in saved_artifacts.items():
            if not isinstance(key, str) or not isinstance(raw_path, str):
                raise StageCheckpointError("checkpoint artifact entry must map string key to path")
            try:
                safe_key = require_safe_slug(key, label="artifact key")
                resolved = require_regular_file(
                    raw_path, allowed_root=work_root, allow_empty=True, label=f"saved artifact {safe_key!r}"
                )
            except PathGuardError as exc:
                raise StageCheckpointError(f"saved artifact {key!r} rejected: {exc}") from exc
            expected = saved_digests.get(key)
            if verify_digests:
                if not isinstance(expected, str) or len(expected) != 64:
                    raise StageCheckpointError(f"saved artifact {key!r} is missing a SHA-256 digest")
                if _sha256_file(resolved) != expected:
                    raise StageCheckpointError(f"saved artifact {key!r} failed SHA-256 verification")
            normalized_artifacts[safe_key] = str(resolved.relative_to(work_root))
            if isinstance(expected, str):
                normalized_digests[safe_key] = expected

        self.artifacts = normalized_artifacts
        self.artifact_digests = normalized_digests
        self.metadata = dict(data.get("metadata") or {})
        self.completed_stages = list(data.get("completed_stages") or [])
        self.current_stage = str(data.get("current_stage") or "")
        self.failed_stage = data.get("failed_stage")
        self.error_detail = data.get("error_detail")


StageHandler = Callable[[StageContext], None]


@dataclass(frozen=True)
class StageRunSummary:
    job_id: str
    job_type: str
    executed_stages: tuple[str, ...]
    skipped_stages: tuple[str, ...]
    completed_stages: tuple[str, ...]
    durations_s: dict[str, float]
    checkpoint_path: Path


class StageRunner:
    """Runs one named production stage or a full/resumed job-type plan with checkpoint recovery."""

    def __init__(self, handlers: Mapping[str, StageHandler]) -> None:
        self._handlers = dict(handlers)

    def _check_prerequisites(self, stage: str, context: StageContext) -> None:
        for req in STAGE_PREREQUISITES.get(stage, ()):
            path = context.artifact_path(req)
            if path is None or not path.is_file():
                raise StageCheckpointError(f"stage {stage!r} requires saved artifact {req!r}, which is missing")

    def _check_upload_policy(
        self,
        stage_name: str,
        context: StageContext,
        plan: StagePlan | None = None,
    ) -> None:
        needs_approval = stage_name == "upload" or (plan is not None and plan.requires_approval)
        if needs_approval and not context.upload_approved:
            raise StageApprovalError(
                f"stage {stage_name!r} requires explicit release approval (set upload_approved=True)"
            )
        if stage_name == "upload" and plan is not None and plan.private_only and context.upload_privacy != "private":
            raise StageApprovalError(
                f"job_type {plan.job_type!r} enforces private_only uploads "
                f"(got upload_privacy={context.upload_privacy!r})"
            )

    def run_stage(
        self,
        stage_name: str,
        context: StageContext,
        *,
        restore_first: bool = False,
        check_prerequisites: bool = True,
    ) -> StageRunSummary:
        """Execute exactly one named production stage and persist the checkpoint."""
        if stage_name not in self._handlers:
            raise ValueError(f"unknown production stage {stage_name!r}; registered: {sorted(self._handlers)}")
        Path(context.work_dir).mkdir(parents=True, exist_ok=True)
        if restore_first and context.checkpoint_path().is_file():
            context.restore(verify_digests=True)
        self._check_upload_policy(stage_name, context)
        if check_prerequisites:
            self._check_prerequisites(stage_name, context)

        context.current_stage = stage_name
        context.failed_stage = None
        context.error_detail = None
        t0 = time.monotonic()
        try:
            self._handlers[stage_name](context)
        except Exception as exc:
            context.failed_stage = stage_name
            context.error_detail = str(exc)
            context.save()
            raise StageExecutionError(stage_name, exc) from exc

        elapsed = round(time.monotonic() - t0, 4)
        if stage_name not in context.completed_stages:
            context.completed_stages.append(stage_name)
        ckpt = context.save()
        return StageRunSummary(
            job_id=context.job_id,
            job_type=f"stage:{stage_name}",
            executed_stages=(stage_name,),
            skipped_stages=(),
            completed_stages=tuple(context.completed_stages),
            durations_s={stage_name: elapsed},
            checkpoint_path=ckpt,
        )

    def run_plan(
        self,
        job_type: str,
        context: StageContext,
        *,
        start_from: str | None = None,
        resume: bool = False,
    ) -> StageRunSummary:
        """Execute a job-type plan, optionally resuming from `start_from` or saved failure checkpoint."""
        plan = resolve_job_type_plan(job_type)
        stages = list(plan.stages)
        Path(context.work_dir).mkdir(parents=True, exist_ok=True)

        if resume or start_from is not None:
            if context.checkpoint_path().is_file():
                context.restore(verify_digests=True)
            elif start_from is not None and start_from != stages[0]:
                # Allow caller-provided pre-populated artifacts in context even without a prior checkpoint file.
                pass

        if start_from is not None:
            if start_from not in stages:
                raise ValueError(f"stage {start_from!r} is not part of job_type {job_type!r} ({stages})")
            start_idx = stages.index(start_from)
        elif resume and context.failed_stage in stages:
            start_idx = stages.index(context.failed_stage)
        elif resume:
            remaining = [i for i, s in enumerate(stages) if s not in context.completed_stages]
            start_idx = remaining[0] if remaining else len(stages)
        else:
            start_idx = 0

        skipped: list[str] = list(stages[:start_idx])
        executed: list[str] = []
        durations: dict[str, float] = {}

        for stage_name in stages[start_idx:]:
            self._check_upload_policy(stage_name, context, plan=plan)
            if stage_name not in self._handlers:
                raise ValueError(f"no handler registered for stage {stage_name!r}")
            self._check_prerequisites(stage_name, context)
            context.current_stage = stage_name
            context.failed_stage = None
            context.error_detail = None
            t0 = time.monotonic()
            try:
                self._handlers[stage_name](context)
            except Exception as exc:
                context.failed_stage = stage_name
                context.error_detail = str(exc)
                context.save()
                raise StageExecutionError(stage_name, exc) from exc
            durations[stage_name] = round(time.monotonic() - t0, 4)
            executed.append(stage_name)
            if stage_name not in context.completed_stages:
                context.completed_stages.append(stage_name)
            context.save()

        ckpt = context.save()
        return StageRunSummary(
            job_id=context.job_id,
            job_type=plan.job_type,
            executed_stages=tuple(executed),
            skipped_stages=tuple(skipped),
            completed_stages=tuple(context.completed_stages),
            durations_s=durations,
            checkpoint_path=ckpt,
        )

    @classmethod
    def for_settings(
        cls,
        settings: Any = None,
        *,
        uploader: StageHandler | None = None,
    ) -> StageRunner:
        """Create a StageRunner bound to Video Studio's real production stage handlers."""
        return cls(build_studio_stage_handlers(settings, uploader=uploader))


def build_studio_stage_handlers(
    settings: Any = None,
    *,
    uploader: StageHandler | None = None,
) -> dict[str, StageHandler]:
    """Bind Video Studio's real script, narration, captions, music, media, timeline, render, thumbnail, and upload."""
    from video_studio.audio import wav_duration_ms
    from video_studio.captions import cues_for_sentence, to_srt
    from video_studio.config import get_settings
    from video_studio.music_selector import MusicSelector
    from video_studio.pipeline import build_providers, build_script_provider
    from video_studio.render import render
    from video_studio.timeline import Asset, AudioClip, Caption, Provenance, Timeline, VisualClip

    cfg = settings if settings is not None else get_settings()

    def _run_script(ctx: StageContext) -> None:
        topic = ctx.topic.strip() or "Untitled Video"
        script = build_script_provider(cfg).generate(topic)
        queries = list(getattr(script, "search_terms", None) or script.sentences)
        out = Path(ctx.work_dir) / "script.json"
        out.write_text(
            json.dumps(
                {
                    "title": script.title,
                    "sentences": list(script.sentences),
                    "visual_queries": queries,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        ctx.record_artifact("script_path", out)

    def _run_narration(ctx: StageContext) -> None:
        script_path = ctx.artifact_path("script_path")
        assert script_path is not None
        data = json.loads(script_path.read_text(encoding="utf-8"))
        text = " ".join(data.get("sentences") or [ctx.topic or "Narration"])
        provs = build_providers(cfg)
        out = Path(ctx.work_dir) / "narration.wav"
        provs.tts.synthesize(text, out)
        ctx.record_artifact("narration_path", out)

    def _run_captions(ctx: StageContext) -> None:
        narration = ctx.artifact_path("narration_path")
        assert narration is not None
        script_path = ctx.artifact_path("script_path")
        sentences = (
            json.loads(script_path.read_text(encoding="utf-8")).get("sentences")
            if script_path and script_path.is_file()
            else [ctx.topic or "Caption"]
        )
        total_ms = max(1000, wav_duration_ms(narration))
        per_ms = max(300, total_ms // max(1, len(sentences)))
        cues = []
        cursor = 0
        for sentence in sentences:
            cues.extend(cues_for_sentence(sentence, cursor, per_ms))
            cursor += per_ms
        out = Path(ctx.work_dir) / "captions.srt"
        out.write_text(to_srt(cues), encoding="utf-8")
        ctx.record_artifact("captions_path", out)

    def _run_music(ctx: StageContext) -> None:
        genre = str(ctx.metadata.get("music_genre") or "ambient")
        selector = MusicSelector(cfg.data_dir / "music-cache")
        selected = selector.select(
            genre,
            work_dir=Path(ctx.work_dir),
            seed=ctx.job_id,
            allow_download=False,
            allow_procedural_fallback=True,
            duration_s=5.0,
        )
        if selected is None:
            raise RuntimeError(f"music stage produced no track for genre {genre!r}")
        ctx.record_artifact("music_path", selected.path)

    def _run_media(ctx: StageContext) -> None:
        script_path = ctx.artifact_path("script_path")
        assert script_path is not None
        data = json.loads(script_path.read_text(encoding="utf-8"))
        queries = data.get("visual_queries") or data.get("sentences") or [ctx.topic or "scene"]
        provs = build_providers(cfg)
        media_dir = Path(ctx.work_dir) / "media"
        media_dir.mkdir(parents=True, exist_ok=True)
        items: list[dict[str, Any]] = []
        for idx, query in enumerate(queries):
            res = provs.media.fetch(str(query), idx, media_dir, 1080, 1920)
            rel = str(res.path.resolve().relative_to(Path(ctx.work_dir).resolve()))
            items.append(
                {
                    "id": f"v{idx}",
                    "kind": res.kind,
                    "path": rel,
                    "sha256": _sha256_file(res.path),
                    "provenance": res.provenance.model_dump(mode="json"),
                }
            )
        manifest = Path(ctx.work_dir) / "media_manifest.json"
        manifest.write_text(json.dumps({"items": items}, indent=2) + "\n", encoding="utf-8")
        ctx.record_artifact("media_manifest_path", manifest)

    def _run_timeline(ctx: StageContext) -> None:
        narration = ctx.artifact_path("narration_path")
        assert narration is not None
        duration_ms = max(1000, wav_duration_ms(narration))
        manifest_path = ctx.artifact_path("media_manifest_path")
        if manifest_path is None:
            _run_media(ctx)
            manifest_path = ctx.artifact_path("media_manifest_path")
        assert manifest_path is not None
        media_items = json.loads(manifest_path.read_text(encoding="utf-8")).get("items") or []
        assets = [
            Asset(
                id=m["id"],
                kind=m["kind"],
                path=m["path"],
                sha256=m["sha256"],
                provenance=Provenance.model_validate(m["provenance"]),
            )
            for m in media_items
        ]
        nar_rel = str(narration.resolve().relative_to(Path(ctx.work_dir).resolve()))
        assets.append(
            Asset(
                id="narration",
                kind="audio",
                path=nar_rel,
                sha256=_sha256_file(narration),
                provenance=Provenance(source="tts", license="generated"),
            )
        )
        seg_ms = max(250, duration_ms // max(1, len(media_items)))
        clips: list[Any] = []
        cursor = 0
        for idx, m in enumerate(media_items):
            d = duration_ms - cursor if idx == len(media_items) - 1 else seg_ms
            clips.append(VisualClip(asset_id=m["id"], start_ms=cursor, duration_ms=max(100, d)))
            cursor += d
        clips.append(AudioClip(asset_id="narration", start_ms=0, duration_ms=duration_ms))
        script_path = ctx.artifact_path("script_path")
        if script_path and script_path.is_file():
            sents = json.loads(script_path.read_text(encoding="utf-8")).get("sentences") or []
            if sents:
                clips.append(Caption(text=str(sents[0])[:180], start_ms=0, duration_ms=min(duration_ms, 2000)))
        tl = Timeline(width=1080, height=1920, fps=30, duration_ms=duration_ms, assets=assets, items=clips)
        out = Path(ctx.work_dir) / "timeline.json"
        out.write_text(tl.model_dump_json(indent=2) + "\n", encoding="utf-8")
        ctx.record_artifact("timeline_path", out)

    def _run_render(ctx: StageContext) -> None:
        tl_path = ctx.artifact_path("timeline_path")
        assert tl_path is not None
        tl = Timeline.model_validate_json(tl_path.read_text(encoding="utf-8"))
        out = Path(ctx.work_dir) / "output.mp4"
        render(tl, Path(ctx.work_dir), Path(ctx.work_dir) / "work", out)
        ctx.record_artifact("video_path", out)

    def _run_thumbnail(ctx: StageContext) -> None:
        from video_studio.providers.offline import ProceduralMediaProvider

        thumb_dir = Path(ctx.work_dir) / "thumbnail"
        res = ProceduralMediaProvider().fetch(ctx.topic or "thumbnail", 0, thumb_dir, 1280, 720)
        ctx.record_artifact("thumbnail_path", res.path)

    def _run_upload(ctx: StageContext) -> None:
        if not ctx.upload_approved:
            raise StageApprovalError("upload stage requires explicit release approval (upload_approved=True)")
        if uploader is None:
            raise StageApprovalError("no upload target configured for release stage")
        uploader(ctx)

    return {
        "script": _run_script,
        "narration": _run_narration,
        "captions": _run_captions,
        "music": _run_music,
        "media": _run_media,
        "timeline": _run_timeline,
        "render": _run_render,
        "thumbnail": _run_thumbnail,
        "upload": _run_upload,
    }
