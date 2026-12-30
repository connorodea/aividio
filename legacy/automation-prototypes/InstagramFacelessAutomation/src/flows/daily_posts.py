from __future__ import annotations

import logging
from typing import Iterable, List

from prefect import flow, task

from pipeline.config import load_page_configs
from pipeline.content import ContentComposer
from pipeline.instagram import InstagramPublisher
from pipeline.metrics import estimate_revenue, extract_view_count
from pipeline.models import ContentJob, JobStatus, PageConfig
from pipeline.persistence import write_job_snapshot
from pipeline.post_builder import build_post
from pipeline.settings import load_settings
from pipeline.validate import validate_media

logger = logging.getLogger(__name__)


def load_active_pages() -> Iterable[PageConfig]:
    return load_page_configs()


@task
def create_and_publish(page_config: PageConfig) -> List[ContentJob]:
    jobs: List[ContentJob] = []
    settings = load_settings()
    composer = ContentComposer(settings=settings)
    publisher = InstagramPublisher(
        page_config.credentials,
        api_version=settings.graph_api_version,
    )
    for _ in range(page_config.daily_posts):
        job = composer.create_job(page_config)
        validate_media(job)
        payload = build_post(job)
        try:
            publisher.publish(job, payload)
            try:
                insights = publisher.fetch_insights(job.post_result["media_id"])
                job.post_result["insights"] = insights
                views = extract_view_count(insights)
                if views is not None:
                    job.post_result["estimated_revenue"] = estimate_revenue(views)
            except Exception as insight_error:  # noqa: BLE001
                logger.debug("Insights fetch failed for job %s: %s", job.id, insight_error)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Failed to publish job %s: %s", job.id, exc)
            job.status = JobStatus.FAILED
            job.post_result["failure_reason"] = str(exc)
        finally:
            write_job_snapshot(job, settings)
        jobs.append(job)
    return jobs


@flow(name="daily-instagram-posts")
def daily_instagram_posts() -> None:
    for page in load_active_pages():
        create_and_publish.submit(page)


if __name__ == "__main__":
    daily_instagram_posts()
