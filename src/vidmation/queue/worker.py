"""Job worker — polls the database for queued jobs and executes them."""

from __future__ import annotations

import logging
import signal
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from vidmation.config.profiles import ChannelProfile, load_profile
from vidmation.config.settings import Settings, get_settings
from vidmation.db.engine import get_session, init_db
from vidmation.db.repos import ChannelRepo, JobRepo, VideoRepo
from vidmation.models.job import Job, JobStatus, JobType
from vidmation.models.video import VideoStatus
from vidmation.pipeline.context import PipelineContext
from vidmation.pipeline.orchestrator import PipelineError, PipelineOrchestrator
from vidmation.pipeline.stages import STAGE_REGISTRY, stage_clip_source
from vidmation.services.clipsmachine import jobs as clip_jobs

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)


# Map job types to the subset of stages they should run
# The topic→video pipeline, named explicitly so adding standalone stages (e.g.
# clip_source) to STAGE_REGISTRY never pulls them into the full generation flow.
_TOPIC_PIPELINE: list[str] = [
    "script_generation", "tts", "captions", "music_selection",
    "ai_video_generation", "media_sourcing", "video_assembly",
    "thumbnail", "upload",
]

_JOB_TYPE_STAGES: dict[JobType, list[str]] = {
    JobType.FULL_PIPELINE: _TOPIC_PIPELINE,
    JobType.SCRIPT_ONLY: ["script_generation"],
    JobType.TTS_ONLY: ["tts"],
    JobType.VIDEO_ONLY: ["media_sourcing", "video_assembly"],
    JobType.UPLOAD_ONLY: ["upload"],
    JobType.THUMBNAIL_ONLY: ["thumbnail"],
}


class JobWorker:
    """Single-threaded job worker that polls the DB for queued jobs.

    Usage::

        worker = JobWorker()
        worker.run_forever()       # blocks until SIGTERM / SIGINT
    """

    def __init__(
        self,
        settings: Settings | None = None,
        poll_interval: float = 5.0,
    ) -> None:
        self.settings = settings or get_settings()
        self.poll_interval = poll_interval
        self._running = False

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------

    def run_forever(self) -> None:
        """Poll for queued jobs and execute them.  Blocks until shutdown."""
        self._running = True
        self._install_signal_handlers()

        init_db()
        logger.info(
            "Worker started — polling every %.1fs (Ctrl+C to stop)",
            self.poll_interval,
        )

        while self._running:
            try:
                job = self._claim_next_job()
                if job:
                    self._execute_job(job)
                else:
                    time.sleep(self.poll_interval)
            except KeyboardInterrupt:
                logger.info("KeyboardInterrupt received — shutting down")
                break
            except Exception:
                logger.error("Unexpected worker error", exc_info=True)
                time.sleep(self.poll_interval)

        logger.info("Worker stopped")

    def shutdown(self) -> None:
        """Signal the worker to stop after the current job finishes."""
        logger.info("Shutdown requested")
        self._running = False

    # ------------------------------------------------------------------
    # Job lifecycle
    # ------------------------------------------------------------------

    def _claim_next_job(self) -> Job | None:
        """Atomically claim the next queued job from the database."""
        session = get_session()
        try:
            repo = JobRepo(session)
            job = repo.claim_next()
            return job
        except Exception:
            logger.error("Error claiming job", exc_info=True)
            return None
        finally:
            session.close()

    def _execute_job(self, job: Job) -> None:
        """Build context and run the pipeline for a single job."""
        logger.info("Executing job %s (type=%s, video=%s)", job.id, job.job_type.value, job.video_id)

        upload_only = job.job_type == JobType.UPLOAD_ONLY
        clipping = job.job_type == JobType.CLIP_FROM_SOURCE
        session = get_session()
        try:
            # Mark job as running with a start time
            job_repo = JobRepo(session)
            started = datetime.now(timezone.utc)
            if clipping:
                if not job_repo.transition(
                    job.id, (JobStatus.RUNNING,), JobStatus.RUNNING, started_at=started
                ):
                    return
            elif db_job := job_repo.get(job.id):
                db_job.started_at = started
                session.commit()

            # Load related data
            video_repo = VideoRepo(session)
            video = video_repo.get(job.video_id)
            if not video:
                self._fail_job(session, job.id, "Video record not found")
                return

            channel_repo = ChannelRepo(session)
            channel = channel_repo.get(video.channel_id)
            if not channel:
                self._fail_job(session, job.id, "Channel record not found", upload_only=upload_only)
                return

            if clipping:
                plan = clip_jobs.clip_plan(video)
                if clip_jobs.clip_metadata(video).get(clip_jobs.ACTIVE_JOB_KEY) != job.id:
                    raise ValueError("The clip attempt is no longer current")
                source = clip_jobs.owned_source(session, plan.source_video_id, video.user_id, video.channel_id)
                if source is None:
                    raise ValueError("The selected source video is unavailable")
                path = clip_jobs.source_path(self.settings, source)

            # Load channel profile
            if upload_only:
                profile = load_profile(channel.profile_path)
            else:
                profile = self._load_channel_profile(channel.profile_path)
                video.status = VideoStatus.GENERATING
                session.commit()

            # Build pipeline context
            work_dir = (
                clip_jobs.attempt_directory(self.settings, video.id, job.id)
                if clipping
                else self.settings.data_dir / "work" / video.id
            )
            work_dir.mkdir(parents=True, exist_ok=True)
            ctx = PipelineContext(
                video_id=video.id,
                channel_profile=profile,
                topic=video.topic_prompt,
                format=video.format,
                work_dir=work_dir,
                channel_id=channel.id,
                youtube_channel_id=channel.youtube_channel_id,
                upload_only=upload_only,
            )
            if clipping:
                ctx.clip_plan = plan.model_dump(mode="json")
                ctx.clip_source_path = path
            elif upload_only:
                if not video.file_path or not Path(video.file_path).is_file():
                    raise ValueError("Upload requires an existing rendered video file")
                ctx.final_video_path = Path(video.file_path)
                ctx.thumbnail_path = Path(video.thumbnail_path) if video.thumbnail_path else None
                if video.user_id is not None:
                    expected = self.settings.output_dir.resolve() / f"{video.id}_final.mp4"
                    if ctx.final_video_path.resolve() != expected:
                        raise ValueError("Upload requires the generated render for the selected video")
                    if ctx.thumbnail_path and ctx.thumbnail_path.resolve() != work_dir.resolve() / "thumbnail.png":
                        raise ValueError("Upload requires the generated thumbnail for the selected video")
                ctx.script = {
                    **(video.script_json or {}),
                    "title": video.title or video.topic_prompt,
                    "description": video.description,
                    "tags": video.tags,
                }
            elif job.resume_from_stage:
                ctx.restore_progress()

            # Determine which stages to run
            stages = self._get_stages_for_job(job)

            # Build and run orchestrator
            orchestrator = PipelineOrchestrator(
                stages=stages,
                settings=self.settings,
            )

            start_from = None if clipping else job.resume_from_stage

            orchestrator.run(ctx, job_id=job.id, start_from=start_from, mark_complete=False)
            if self._complete_job(session, job.id, video.id, ctx, clipping=clipping):
                logger.info("Job %s completed successfully", job.id)
            elif clipping:
                clip_jobs.discard_clips(ctx.work_dir, len(ctx.clip_artifacts))

        except PipelineError:
            logger.error("Job %s failed in the pipeline", job.id, exc_info=True)
        except Exception as exc:
            session.rollback()
            self._fail_job(session, job.id, str(exc), upload_only=upload_only)
        finally:
            session.close()

    def _get_stages_for_job(self, job: Job) -> list[tuple[str, callable]]:
        """Return the filtered stage list based on job type."""
        if job.job_type == JobType.CLIP_FROM_SOURCE:
            return [("clip_source", stage_clip_source)]
        allowed = _JOB_TYPE_STAGES.get(job.job_type, [name for name, _ in STAGE_REGISTRY])
        return [(name, fn) for name, fn in STAGE_REGISTRY if name in allowed]

    def _load_channel_profile(self, profile_path: str) -> ChannelProfile:
        """Load a channel profile, falling back to default."""
        from vidmation.config.profiles import get_default_profile

        try:
            return load_profile(profile_path)
        except FileNotFoundError:
            logger.warning(
                "Profile not found at %s, using defaults", profile_path
            )
            return get_default_profile()

    def _complete_job(
        self, session, job_id: str, video_id: str, ctx: PipelineContext, *, clipping: bool = False
    ) -> bool:
        """Commit the job and its provider result together."""
        if clipping:
            return self._complete_clip(session, job_id, video_id, ctx)
        job = JobRepo(session).get(job_id)
        video = VideoRepo(session).get(video_id)
        if video is None or job is None:
            raise RuntimeError("Job or video disappeared before completion")
        updates: dict = {}

        if ctx.script:
            updates["title"] = ctx.script.get("title", "")
            updates["description"] = ctx.script.get("description", "")
            updates["tags"] = ctx.script.get("tags", [])
            updates["script_json"] = ctx.script

        if ctx.final_video_path:
            updates["file_path"] = str(ctx.final_video_path)

        if ctx.thumbnail_path:
            updates["thumbnail_path"] = str(ctx.thumbnail_path)

        if ctx.voiceover_duration:
            updates["duration_seconds"] = ctx.voiceover_duration

        if ctx.youtube_video_id:
            updates["youtube_video_id"] = ctx.youtube_video_id
            updates["youtube_url"] = f"https://www.youtube.com/watch?v={ctx.youtube_video_id}"
        for key, value in updates.items():
            setattr(video, key, value)
        video.status = VideoStatus.UPLOADED if ctx.youtube_video_id else VideoStatus.READY
        video.error_message = None
        job.status = JobStatus.COMPLETED
        job.current_stage = "done"
        job.progress_pct = 100
        job.completed_at = datetime.now(timezone.utc)
        session.commit()
        return True

    def _complete_clip(self, session, job_id: str, video_id: str, ctx: PipelineContext) -> bool:
        result = clip_jobs.ClipResultSet.model_validate({"job_id": job_id, "clips": ctx.clip_artifacts})
        if not JobRepo(session).transition(
            job_id, (JobStatus.RUNNING,), JobStatus.COMPLETED,
            completed_at=datetime.now(timezone.utc), current_stage="done", progress_pct=100,
        ):
            return False
        video = VideoRepo(session).get(video_id)
        if video is None or clip_jobs.clip_metadata(video).get(clip_jobs.ACTIVE_JOB_KEY) != job_id:
            session.rollback()
            return False
        video.script_json = {**clip_jobs.clip_metadata(video), clip_jobs.RESULT_KEY: result.model_dump(mode="json")}
        video.duration_seconds = sum(clip.duration_seconds for clip in result.clips)
        video.status, video.error_message = VideoStatus.READY, None
        session.commit()
        return True

    def _fail_job(self, session, job_id: str, error: str, *, upload_only: bool = False) -> None:
        """Mark a job as failed before pipeline execution."""
        job_repo = JobRepo(session)
        job = job_repo.get(job_id)
        if job and job.job_type == JobType.CLIP_FROM_SOURCE:
            if not job_repo.transition(
                job_id, (JobStatus.RUNNING,), JobStatus.FAILED, error_detail=error,
                completed_at=datetime.now(timezone.utc),
            ):
                return
            video = VideoRepo(session).get(job.video_id)
            if video is not None and clip_jobs.clip_metadata(video).get(clip_jobs.ACTIVE_JOB_KEY) == job_id:
                video.status, video.error_message = VideoStatus.FAILED, error
            session.commit()
            logger.error("Job %s failed: %s", job_id, error)
            return
        if job:
            job.status = JobStatus.FAILED
            job.error_detail = error
            job.completed_at = datetime.now(timezone.utc)
            video = None if upload_only else VideoRepo(session).get(job.video_id)
            if video is not None:
                video.status = VideoStatus.FAILED
                video.error_message = error
            session.commit()
        logger.error("Job %s failed: %s", job_id, error)

    # ------------------------------------------------------------------
    # Signal handling
    # ------------------------------------------------------------------

    def _install_signal_handlers(self) -> None:
        """Install handlers for graceful shutdown."""
        def _handler(signum, frame):
            sig_name = signal.Signals(signum).name
            logger.info("Received %s — requesting graceful shutdown", sig_name)
            self._running = False

        signal.signal(signal.SIGTERM, _handler)
        signal.signal(signal.SIGINT, _handler)
