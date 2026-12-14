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
from video_studio.stock_qa import VisionScoreFn, extract_stock_query, score_stock_candidate
from video_studio.timeline import Provenance

SEARCH_URL = "https://pixabay.com/api/videos/"
PER_PAGE = 50
MAX_QUERY_CHARS = 100  # Pixabay rejects longer `q` values
MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024
# Largest first; Pixabay names its renditions by size, not by orientation.
RENDITIONS = ("large", "medium", "small", "tiny")


class PixabayMediaProvider:
    name = "pixabay"

    def __init__(
        self,
        api_key: str,
        client: httpx.Client | None = None,
        *,
        vision_scorer: VisionScoreFn | None = None,
        min_qa_score: float | None = None,
        strict_qa: bool = False,
    ) -> None:
        self._api_key = api_key
        self._owns_client = client is None
        if client is None:
            client = httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0))
        self._client = client
        self._vision_scorer = vision_scorer
        self._min_qa_score = min_qa_score
        self._strict_qa = strict_qa
        self.last_qa_rejected: list[dict[str, Any]] = []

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

    def fetch(
        self,
        query: str,
        index: int,
        out_dir: Path,
        width: int,
        height: int,
        *,
        description: str | None = None,
    ) -> MediaResult:
        scene_desc = description or query
        search_query = extract_stock_query(query) if len(query.split()) > 6 else query
        candidates = self._search(search_query or query, width, height)
        start = index % len(candidates)
        ordered = candidates[start:] + candidates[:start]
        rejected: list[dict[str, Any]] = []
        best_rejected: tuple[float, dict[str, Any], dict[str, Any], str] | None = None
        for hit, rendition in ordered:
            tags = str(hit.get("tags") or "")
            qa = score_stock_candidate(
                scene_desc,
                tags,
                vision_scorer=self._vision_scorer,
                min_score=self._min_qa_score,
            )
            if not qa.passed:
                rejected.append(
                    {
                        "id": hit.get("id"),
                        "url": hit.get("pageURL"),
                        "label": qa.candidate_label,
                        "score": qa.score,
                        "method": qa.method,
                        "reason": qa.reason,
                    }
                )
                if best_rejected is None or qa.score > best_rejected[0]:
                    best_rejected = (qa.score, hit, rendition, qa.method)
                continue
            self.last_qa_rejected = rejected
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
                    qa_score=qa.score if qa.method != "unverified" else None,
                    qa_method=qa.method if qa.method != "unverified" else None,
                ),
            )
        self.last_qa_rejected = rejected
        if best_rejected is not None and not self._strict_qa:
            score_val, hit, rendition, method = best_rejected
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
                    qa_score=score_val,
                    qa_method=method,
                ),
            )
        raise ProviderError("pixabay stock QA rejected all candidates", retryable=False)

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
