from __future__ import annotations

import logging
import time
from typing import Any, Dict, Optional

import requests
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

from .models import ContentJob, JobStatus

logger = logging.getLogger(__name__)


class InstagramPublisher:
    """Wrapper around Meta Graph API for posting Reels/Feed videos."""

    def __init__(
        self,
        credentials: Dict[str, str],
        poll_interval: float = 5.0,
        max_poll_attempts: int = 20,
        api_version: str = "v19.0",
        session: Optional[requests.Session] = None,
    ) -> None:
        self.ig_user_id = credentials["ig_user_id"]
        self.access_token = credentials["access_token"]
        self.poll_interval = poll_interval
        self.max_poll_attempts = max_poll_attempts
        self.api_version = api_version
        self.api_base = f"https://graph.facebook.com/{self.api_version}"
        self.session = session or self._build_session()

    def _build_session(self) -> requests.Session:
        session = requests.Session()
        retry = Retry(
            total=5,
            read=5,
            connect=5,
            backoff_factor=0.5,
            allowed_methods={"GET", "POST"},
            status_forcelist=(429, 500, 502, 503, 504),
        )
        adapter = HTTPAdapter(max_retries=retry)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        return session

    def publish(self, job: ContentJob, payload: Dict[str, str]) -> str:
        job.status = JobStatus.PUBLISHING
        creation_id = self._create_container(payload)
        status = self._wait_for_container(creation_id)
        if status != "FINISHED":
            raise RuntimeError(f"Container {creation_id} did not finish processing (status={status}).")

        media_id = self._publish_media(creation_id)
        job.status = JobStatus.LIVE
        job.post_result.update(
            {
                "media_id": media_id,
                "creation_id": creation_id,
                "status": "published",
                "published_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
        )
        logger.info("Published job %s as media %s", job.id, media_id)
        return media_id

    def _create_container(self, payload: Dict[str, str]) -> str:
        url = f"{self.api_base}/{self.ig_user_id}/media"
        params = {**payload, "access_token": self.access_token}
        response = self.session.post(url, data=params, timeout=30)
        response.raise_for_status()
        data = response.json()
        creation_id = data.get("id")
        if not creation_id:
            raise RuntimeError(f"Missing creation_id in response: {data}")
        logger.debug("Created container %s", creation_id)
        return creation_id

    def _wait_for_container(self, creation_id: str) -> str:
        url = f"{self.api_base}/{creation_id}"
        params = {"fields": "status_code", "access_token": self.access_token}
        for attempt in range(self.max_poll_attempts):
            response = self.session.get(url, params=params, timeout=15)
            response.raise_for_status()
            data = response.json()
            status = data.get("status_code")
            logger.debug("Container %s status attempt %s: %s", creation_id, attempt + 1, status)
            if status in {"FINISHED", "ERROR"}:
                return status
            time.sleep(self.poll_interval)
        raise TimeoutError(f"Container {creation_id} did not finish after {self.max_poll_attempts} attempts.")

    def _publish_media(self, creation_id: str) -> str:
        url = f"{self.api_base}/{self.ig_user_id}/media_publish"
        params = {"creation_id": creation_id, "access_token": self.access_token}
        response = self.session.post(url, data=params, timeout=30)
        response.raise_for_status()
        data = response.json()
        media_id = data.get("id")
        if not media_id:
            raise RuntimeError(f"Missing media_id in response: {data}")
        return media_id

    def fetch_insights(self, media_id: str, metrics: Optional[str] = None) -> Dict[str, Any]:
        metrics = metrics or "impressions,reach,likes,plays,comments,saved"
        url = f"{self.api_base}/{media_id}/insights"
        params = {"metric": metrics, "access_token": self.access_token}
        response = self.session.get(url, params=params, timeout=30)
        response.raise_for_status()
        data = response.json()
        logger.debug("Insights for %s: %s", media_id, data)
        return data
