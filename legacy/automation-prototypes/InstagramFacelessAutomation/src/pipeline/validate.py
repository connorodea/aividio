from __future__ import annotations

import logging
from dataclasses import asdict
from urllib.parse import urlparse

from .models import ContentJob, JobStatus

logger = logging.getLogger(__name__)


def validate_media(job: ContentJob) -> ContentJob:
    """Perform lightweight checks before attempting to publish."""
    if not job.assets.remote_url:
        raise ValueError("Remote media URL is required before publishing.")

    parsed = urlparse(job.assets.remote_url)
    if not parsed.scheme.startswith("http"):
        raise ValueError("Remote media URL must be accessible over HTTP/HTTPS.")

    media_type = job.assets.media_type.lower()
    if media_type == "image" and not job.assets.remote_url.lower().endswith((".jpg", ".jpeg", ".png")):
        raise ValueError("Image URL must end with .jpg, .jpeg, or .png.")
    if media_type == "video" and not job.assets.remote_url.lower().endswith(".mp4"):
        raise ValueError("Video URL must end with .mp4 for Instagram uploads.")

    caption_length = len(job.caption)
    if caption_length > 2200:
        raise ValueError("Caption exceeds Instagram limit.")
    if not job.hashtags:
        logger.warning("No hashtags supplied for job %s", job.id)

    job.status = JobStatus.READY
    logger.debug("Validated job %s: %s", job.id, asdict(job))
    return job
