#!/usr/bin/env python3
"""Run a single posting cycle for all configured Instagram pages."""

from __future__ import annotations

import logging

from pipeline.config import load_page_configs
from pipeline.content import ContentComposer
from pipeline.instagram import InstagramPublisher
from pipeline.metrics import estimate_revenue, extract_view_count
from pipeline.models import JobStatus
from pipeline.persistence import write_job_snapshot
from pipeline.post_builder import build_post
from pipeline.settings import load_settings
from pipeline.validate import validate_media

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s :: %(message)s")
logger = logging.getLogger("post_once")


def main() -> None:
    settings = load_settings()
    composer = ContentComposer(settings=settings)
    pages = load_page_configs()

    for page in pages:
        logger.info("Posting %s items for @%s", page.daily_posts, page.handle)
        publisher = InstagramPublisher(
            page.credentials,
            api_version=settings.graph_api_version,
        )
        for _ in range(page.daily_posts):
            job = composer.create_job(page)
            try:
                validate_media(job)
                payload = build_post(job)
                media_id = publisher.publish(job, payload)
                job.post_result["media_id"] = media_id
                try:
                    insights = publisher.fetch_insights(media_id)
                    job.post_result["insights"] = insights
                    views = extract_view_count(insights)
                    if views is not None:
                        job.post_result["estimated_revenue"] = estimate_revenue(views)
                except Exception as insight_error:  # noqa: BLE001
                    logger.debug("Insights fetch failed for job %s: %s", job.id, insight_error)
                logger.info("Published job %s -> %s", job.id, media_id)
            except Exception as exc:  # noqa: BLE001
                job.status = JobStatus.FAILED
                job.post_result["failure_reason"] = str(exc)
                logger.exception("Job %s failed", job.id)
            finally:
                snapshot = write_job_snapshot(job, settings)
                logger.debug("Job %s snapshot written to %s", job.id, snapshot)


if __name__ == "__main__":
    main()
