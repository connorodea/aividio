"""Pexels stock video provider. Content is free for commercial use under the Pexels License."""

from pathlib import Path
from types import TracebackType
from typing import Any

import httpx

from video_studio.providers import netguard
from video_studio.providers.base import MediaResult, ProviderError
from video_studio.timeline import Provenance

SEARCH_URL = "https://api.pexels.com/videos/search"
PER_PAGE = 15
MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024


class PexelsMediaProvider:
    name = "pexels"

    def __init__(self, api_key: str, client: httpx.Client | None = None) -> None:
        self._api_key = api_key
        self._owns_client = client is None
        if client is None:
            client = httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0))
        self._client = client

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "PexelsMediaProvider":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def fetch(self, query: str, index: int, out_dir: Path, width: int, height: int) -> MediaResult:
        videos = self._search(query)
        start = index % len(videos)
        candidates = videos[start:] + videos[:start]
        last_error: ProviderError | None = None
        for video in candidates:
            try:
                video_file = self._select_file(video, height)
                path = self._download(video["id"], video_file["link"], out_dir)
            except ProviderError as exc:
                if exc.retryable:
                    raise
                last_error = exc
                continue
            user = video.get("user") or {}
            return MediaResult(
                path=path,
                kind="video",
                provenance=Provenance(
                    source="pexels",
                    license="Pexels License",
                    url=video.get("url"),
                    author=user.get("name"),
                ),
            )
        assert last_error is not None
        raise last_error

    def _search(self, query: str) -> list[dict[str, Any]]:
        try:
            response = self._client.get(
                SEARCH_URL,
                params={
                    "query": query,
                    "orientation": "portrait",
                    "size": "medium",
                    "per_page": PER_PAGE,
                },
                headers={"Authorization": self._api_key},
            )
        except httpx.HTTPError as exc:
            raise ProviderError(f"pexels search failed: {exc}", retryable=True) from exc
        self._check_status(response, "search")
        try:
            payload = response.json()
        except ValueError as exc:
            raise ProviderError("pexels search returned malformed JSON", retryable=True) from exc
        videos = payload.get("videos") if isinstance(payload, dict) else None
        if not videos:
            raise ProviderError("no results", retryable=False)
        return sorted(videos, key=lambda item: item["id"])

    @staticmethod
    def _check_status(response: httpx.Response, stage: str) -> None:
        status = response.status_code
        if status < 300:
            return
        retryable = status == 429 or status >= 500
        raise ProviderError(f"pexels {stage} failed with HTTP {status}", retryable=retryable)

    @staticmethod
    def _select_file(video: dict[str, Any], target_height: int) -> dict[str, Any]:
        files = [item for item in (video.get("video_files") or []) if item.get("file_type") == "video/mp4"]
        if not files:
            raise ProviderError("video has no mp4 files", retryable=False)
        tall_enough = [item for item in files if item.get("height", 0) >= target_height]
        if tall_enough:
            return min(
                tall_enough,
                key=lambda item: (item.get("height", 0), -item.get("width", 0)),
            )
        return max(files, key=lambda item: (item.get("height", 0), item.get("width", 0)))

    def _download(self, video_id: int, link: str, out_dir: Path) -> Path:
        netguard.require_public_https(link)
        target = out_dir / f"pexels_{video_id}.mp4"
        part = out_dir / f"{target.name}.part"
        out_dir.mkdir(parents=True, exist_ok=True)
        try:
            with self._client.stream("GET", link) as response:
                self._check_status(response, "download")
                declared = response.headers.get("Content-Length", "")
                if declared.isdigit() and int(declared) > MAX_DOWNLOAD_BYTES:
                    raise ProviderError(
                        f"pexels download for video {video_id} exceeds {MAX_DOWNLOAD_BYTES} bytes",
                        retryable=False,
                    )
                written = 0
                with part.open("wb") as handle:
                    for chunk in response.iter_bytes():
                        written += len(chunk)
                        if written > MAX_DOWNLOAD_BYTES:
                            raise ProviderError(
                                f"pexels download for video {video_id} exceeds {MAX_DOWNLOAD_BYTES} bytes",
                                retryable=False,
                            )
                        handle.write(chunk)
            part.replace(target)
        except httpx.HTTPError as exc:
            part.unlink(missing_ok=True)
            raise ProviderError(f"pexels download failed: {exc}", retryable=True) from exc
        except Exception:
            part.unlink(missing_ok=True)
            raise
        return target
