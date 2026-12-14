# Pixabay search and rendition choice adapted from MoneyPrinterTurbo (https://github.com/harry0703/MoneyPrinterTurbo,
# commit 6992380c5e82, app/services/material.py::search_videos_pixabay). Copyright (c) 2024 Harry. MIT License;
# full notice in THIRD_PARTY_NOTICES.md. Changes: our MediaProvider interface, httpx, retryable errors instead of
# empty results, key redaction, public-https download guard, size cap, and portrait-first ranking with a cover-crop
# fallback (our renderer crops landscape footage to 9:16).
"""Pixabay stock video provider. Content is free for commercial use under the Pixabay Content License."""

import math
from pathlib import Path
from types import TracebackType
from typing import Any

import httpx

from video_studio.providers import netguard
from video_studio.providers.base import MediaResult, ProviderError
from video_studio.timeline import Provenance

SEARCH_URL = "https://pixabay.com/api/videos/"
IMAGE_SEARCH_URL = "https://pixabay.com/api/"
PER_PAGE = 50
MAX_QUERY_CHARS = 100  # Pixabay rejects longer `q` values
MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024
MAX_IMAGE_DOWNLOAD_BYTES = 50 * 1024 * 1024
# Largest first; Pixabay names its renditions by size, not by orientation.
RENDITIONS = ("large", "medium", "small", "tiny")
IMAGE_EXTENSIONS = frozenset({"jpg", "jpeg", "png", "webp"})


class PixabayMediaProvider:
    name = "pixabay"

    def __init__(self, api_key: str, client: httpx.Client | None = None) -> None:
        self._api_key = api_key
        self._owns_client = client is None
        if client is None:
            client = httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0))
        self._client = client

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "PixabayMediaProvider":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def fetch(self, query: str, index: int, out_dir: Path, width: int, height: int) -> MediaResult:
        candidates = self._search(query, width, height)
        hit, rendition = candidates[index % len(candidates)]
        path = self._download(hit["id"], rendition["url"], out_dir)
        page = hit.get("pageURL")
        return MediaResult(
            path=path,
            kind="video",
            provenance=Provenance(
                source="pixabay",
                license="Pixabay Content License",
                url=page if isinstance(page, str) and page.startswith("https://") else None,
                author=hit.get("user") if isinstance(hit.get("user"), str) else None,
            ),
        )

    def _redact(self, text: str) -> str:
        return text.replace(self._api_key, "***") if self._api_key else text

    def _search(self, query: str, width: int, height: int) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        q = " ".join(query.split())[:MAX_QUERY_CHARS]
        if not q:
            raise ProviderError("empty search term", retryable=False)
        try:
            response = self._client.get(
                SEARCH_URL,
                params={"key": self._api_key, "q": q, "video_type": "all", "safesearch": "true", "per_page": PER_PAGE},
            )
        except httpx.HTTPError as exc:
            raise ProviderError(f"pixabay search failed: {self._redact(str(exc))}", retryable=True) from exc
        self._check_status(response, "search")
        try:
            payload = response.json()
        except ValueError as exc:
            raise ProviderError("pixabay search returned malformed JSON", retryable=True) from exc
        hits = payload.get("hits") if isinstance(payload, dict) else None
        if not isinstance(hits, list):
            raise ProviderError("pixabay search returned an unsupported response", retryable=True)
        ranked = []
        for hit in hits:
            if not isinstance(hit, dict) or not isinstance(hit.get("id"), int):
                continue
            duration = hit.get("duration")
            if isinstance(duration, bool) or not isinstance(duration, (int, float)) or not math.isfinite(duration):
                continue
            rendition = self._select(hit.get("videos"), width, height)
            if rendition is None:
                continue
            w, h = rendition["width"], rendition["height"]
            # Portrait renditions that need no upscaling first, then anything else by size (cropped to fit).
            ranked.append(((h >= w and h >= height and w >= width, h * w), hit["id"], hit, rendition))
        if not ranked:
            raise ProviderError("no results", retryable=False)
        ranked.sort(key=lambda item: (not item[0][0], -item[0][1], item[1]))
        return [(hit, rendition) for _, _, hit, rendition in ranked]

    @staticmethod
    def _select(videos: object, width: int, height: int) -> dict[str, Any] | None:
        """The smallest rendition covering the frame, else the largest one."""
        if not isinstance(videos, dict):
            return None
        usable = []
        for key in RENDITIONS:
            item = videos.get(key)
            if not isinstance(item, dict) or not isinstance(item.get("url"), str) or not item["url"]:
                continue
            try:
                w, h = int(item["width"]), int(item["height"])
            except (KeyError, OverflowError, TypeError, ValueError):
                continue
            if w > 0 and h > 0:
                usable.append({"url": item["url"], "width": w, "height": h})
        if not usable:
            return None
        covering = [r for r in usable if r["width"] >= width and r["height"] >= height]
        if covering:
            return min(covering, key=lambda r: r["width"] * r["height"])
        return max(usable, key=lambda r: r["width"] * r["height"])

    @staticmethod
    def _check_status(response: httpx.Response, stage: str) -> None:
        status = response.status_code
        if status < 300:
            return
        retryable = status == 429 or status >= 500
        raise ProviderError(f"pixabay {stage} failed with HTTP {status}", retryable=retryable)

    def _download(self, video_id: int, link: str, out_dir: Path) -> Path:
        netguard.require_public_https(link)
        target = out_dir / f"pixabay_{video_id}.mp4"
        part = out_dir / f"{target.name}.part"
        out_dir.mkdir(parents=True, exist_ok=True)
        too_big = f"pixabay download for video {video_id} exceeds {MAX_DOWNLOAD_BYTES} bytes"
        try:
            with self._client.stream("GET", link) as response:
                self._check_status(response, "download")
                declared = response.headers.get("Content-Length", "")
                if declared.isdigit() and int(declared) > MAX_DOWNLOAD_BYTES:
                    raise ProviderError(too_big, retryable=False)
                written = 0
                with part.open("wb") as handle:
                    for chunk in response.iter_bytes():
                        written += len(chunk)
                        if written > MAX_DOWNLOAD_BYTES:
                            raise ProviderError(too_big, retryable=False)
                        handle.write(chunk)
            part.replace(target)
        except httpx.HTTPError as exc:
            part.unlink(missing_ok=True)
            raise ProviderError(f"pixabay download failed: {self._redact(str(exc))}", retryable=True) from exc
        except Exception:
            part.unlink(missing_ok=True)
            raise
        return target

    # --- still images (G65) ----------------------------------------------------------------------------------

    def search_images(
        self,
        query: str,
        *,
        count: int = 5,
        orientation: str = "all",
        image_type: str = "photo",
    ) -> list[dict[str, Any]]:
        """Search Pixabay's still-image endpoint, keeping source IDs and attribution."""
        q = " ".join(query.split())[:MAX_QUERY_CHARS]
        if not q:
            raise ProviderError("empty search term", retryable=False)
        per_page = max(3, min(PER_PAGE, int(count)))
        params = {
            "key": self._api_key,
            "q": q,
            "image_type": image_type,
            "orientation": orientation,
            "safesearch": "true",
            "per_page": per_page,
        }
        try:
            response = self._client.get(IMAGE_SEARCH_URL, params=params)
        except httpx.HTTPError as exc:
            raise ProviderError(f"pixabay image search failed: {self._redact(str(exc))}", retryable=True) from exc
        self._check_status(response, "image search")
        try:
            payload = response.json()
        except ValueError as exc:
            raise ProviderError("pixabay image search returned malformed JSON", retryable=True) from exc
        hits = payload.get("hits") if isinstance(payload, dict) else None
        if not isinstance(hits, list):
            raise ProviderError("pixabay image search returned an unsupported response", retryable=True)

        results: list[dict[str, Any]] = []
        for hit in hits:
            if not isinstance(hit, dict) or not isinstance(hit.get("id"), int):
                continue
            download_url = hit.get("largeImageURL") or hit.get("webformatURL") or ""
            if not isinstance(download_url, str) or not download_url:
                continue
            user = hit.get("user") if isinstance(hit.get("user"), str) and hit.get("user") else "Unknown"
            page_url = hit.get("pageURL") if isinstance(hit.get("pageURL"), str) else ""
            results.append(
                {
                    "id": str(hit["id"]),
                    "source_id": hit["id"],
                    "url": page_url,
                    "download_url": download_url,
                    "width": int(hit.get("imageWidth") or hit.get("webformatWidth") or 0),
                    "height": int(hit.get("imageHeight") or hit.get("webformatHeight") or 0),
                    "source": "pixabay",
                    "author": user,
                    "attribution": f"Image by {user} on Pixabay",
                    "license": "Pixabay Content License",
                }
            )
            if len(results) >= count:
                break
        return results

    def fetch_image(self, query: str, index: int, out_dir: Path, width: int, height: int) -> MediaResult:
        """Search Pixabay still photos, rank for the target frame aspect, download, and return provenance."""
        orientation = "vertical" if height > width else ("horizontal" if width > height else "all")
        hits = self.search_images(query, count=PER_PAGE, orientation=orientation)
        if not hits and orientation != "all":
            hits = self.search_images(query, count=PER_PAGE, orientation="all")
        if not hits:
            raise ProviderError("no image results", retryable=False)

        want_portrait = height >= width
        ranked = sorted(
            hits,
            key=lambda item: (
                not (
                    (item["height"] >= item["width"]) == want_portrait
                    and item["width"] >= width
                    and item["height"] >= height
                ),
                -(item["width"] * item["height"]),
                item["source_id"],
            ),
        )
        chosen = ranked[index % len(ranked)]
        path = self._download_image(chosen["source_id"], chosen["download_url"], out_dir)
        page = chosen["url"]
        return MediaResult(
            path=path,
            kind="image",
            provenance=Provenance(
                source="pixabay",
                license="Pixabay Content License",
                url=page if isinstance(page, str) and page.startswith("https://") else None,
                author=chosen["author"] if chosen["author"] != "Unknown" else None,
            ),
        )

    def _download_image(self, image_id: int, link: str, out_dir: Path) -> Path:
        from urllib.parse import urlsplit

        netguard.require_public_https(link)
        suffix = Path(urlsplit(link).path).suffix.lstrip(".").lower()
        ext = "jpg" if suffix == "jpeg" else (suffix if suffix in IMAGE_EXTENSIONS else "jpg")
        target = out_dir / f"pixabay_img_{image_id}.{ext}"
        part = out_dir / f"{target.name}.part"
        out_dir.mkdir(parents=True, exist_ok=True)
        too_big = f"pixabay image download for {image_id} exceeds {MAX_IMAGE_DOWNLOAD_BYTES} bytes"
        try:
            with self._client.stream("GET", link) as response:
                self._check_status(response, "image download")
                declared = response.headers.get("Content-Length", "")
                if declared.isdigit() and int(declared) > MAX_IMAGE_DOWNLOAD_BYTES:
                    raise ProviderError(too_big, retryable=False)
                written = 0
                with part.open("wb") as handle:
                    for chunk in response.iter_bytes():
                        written += len(chunk)
                        if written > MAX_IMAGE_DOWNLOAD_BYTES:
                            raise ProviderError(too_big, retryable=False)
                        handle.write(chunk)
            part.replace(target)
        except httpx.HTTPError as exc:
            part.unlink(missing_ok=True)
            raise ProviderError(f"pixabay image download failed: {self._redact(str(exc))}", retryable=True) from exc
        except Exception:
            part.unlink(missing_ok=True)
            raise
        return target


class PixabayImageProvider(PixabayMediaProvider):
    """MediaProvider adapter that fetches still photos from Pixabay."""

    name = "pixabay_image"

    def fetch(self, query: str, index: int, out_dir: Path, width: int, height: int) -> MediaResult:
        return self.fetch_image(query, index, out_dir, width, height)
