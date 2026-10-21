"""Celery tasks for video generation pipeline."""

from celery import Celery
from sqlalchemy.orm import Session
from datetime import datetime
import os

from .database import SessionLocal, Job, JobStatus

redis_url = os.getenv("REDIS_URL", "redis://localhost:6379/0")
celery_app = Celery("video_studio", broker=redis_url, backend=redis_url)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    task_soft_time_limit=300,
    task_time_limit=600,
)


@celery_app.task(name="generate_video", bind=True, max_retries=3)
def generate_video(self, job_id: str):
    """Generate video for a job.

    Task: topic -> script -> footage -> voiceover -> captions -> render -> upload
    """
    db = SessionLocal()
    try:
        job = db.query(Job).filter(Job.id == job_id).first()
        if not job:
            raise ValueError(f"Job {job_id} not found")

        # Update job status
        job.status = JobStatus.RENDERING
        job.started_at = datetime.utcnow()
        db.commit()

        # TODO: Implement actual pipeline:
        # 1. Generate script from topic (LLM)
        # 2. Search and fetch stock footage
        # 3. Generate voiceover (Piper TTS)
        # 4. Transcribe and align captions (faster-whisper)
        # 5. Build timeline JSON
        # 6. Render MP4 via FFmpeg
        # 7. Upload to S3 with signed URL

        # For now, mark as completed
        job.status = JobStatus.COMPLETED
        job.completed_at = datetime.utcnow()
        job.output_url = f"s3://video-studio/jobs/{job_id}/output.mp4"
        db.commit()

    except Exception as exc:
        job = db.query(Job).filter(Job.id == job_id).first()
        job.retry_count += 1
        job.error = str(exc)

        if self.request.retries < self.max_retries:
            db.commit()
            raise self.retry(exc=exc, countdown=60)  # Retry after 60 seconds
        else:
            job.status = JobStatus.FAILED
            db.commit()
            raise

    finally:
        db.close()


@celery_app.task(name="cleanup_job")
def cleanup_job(job_id: str):
    """Clean up temporary files after job completion or failure."""
    # TODO: Remove temporary files, logs, etc.
    pass
