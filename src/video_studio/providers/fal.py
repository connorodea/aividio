"""fal.ai queue-API media providers: cheap AI images and short vertical video clips."""

import hashlib
import json
import time
from collections.abc import Callable
from pathlib import Path
from types import TracebackType
from typing import Any
from urllib.parse import urlsplit

import httpx

from video_studio.providers import netguard
from video_studio.providers.base import MediaResult, ProviderError
from video_studio.providers.budget import CostBudget, FallbackMediaProvider, Reservation  # noqa: F401  (re-exported)
from video_studio.timeline import Provenance

QUEUE_URL = "https://queue.fal.run"
MAX_IMAGE_BYTES = 50 * 1024 * 1024
MAX_VIDEO_BYTES = 200 * 1024 * 1024
LONG_SIDE_CAP = 1440
SIZE_STEP = 16

IMAGE_PROMPT = "{query}, vertical 9:16 photograph, natural light, high detail, no text, no watermark"
VIDEO_PROMPT = "{query}, vertical 9:16 video, smooth camera motion, natural light, high detail, no text, no watermark"
VIDEO_NEGATIVE_PROMPT = "text, watermark, low quality, distorted"

IMAGE_LICENSE = "AI-generated; FLUX.1 [schnell] Apache-2.0"
VIDEO_LICENSE = "AI-generated; LTX-Video (OpenRAIL-M)"

IMAGE_EXTENSIONS = {"image/jpeg": "jpg", "image/png": "png"}


def _fit_size(width: int, height: int) -> tuple[int, int]:
    """Scale (width, height) so the long side fits LONG_SIDE_CAP; snap each side to a multiple of 16."""
    long_side = max(width, height)
    scale = LONG_SIDE_CAP / long_side if long_side > LONG_SIDE_CAP else 1.0

    def snap(value: float) -> int:
        return max(SIZE_STEP, int(round(value * scale / SIZE_STEP)) * SIZE_STEP)

    return snap(width), snap(height)


class FalClient:
    """Minimal fal.ai queue client: submit, poll until COMPLETED, fetch result, stream download."""

    def __init__(
        self,
        api_key: str,
        client: httpx.Client | None = None,
        poll_interval_s: float = 1.0,
        timeout_s: float = 300.0,
        sleep=time.sleep,
        clock=time.monotonic,
    ) -> None:
        self._api_key = api_key
        self._poll_interval_s = poll_interval_s
        self._timeout_s = timeout_s
        self._sleep = sleep
        self._clock = clock
        self._owns_client = client is None
        if client is None:
            client = httpx.Client(timeout=httpx.Timeout(self._timeout_s, connect=10.0))
        self._client = client

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "FalClient":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def run(
        self,
        model_id: str,
        payload: dict[str, Any],
        *,
        idempotency_key: str | None = None,
        on_submitted: Callable[[dict[str, Any]], None] | None = None,
        resume: tuple[str, str, str] | None = None,
    ) -> dict[str, Any]:
        """Submit to fal queue (or resume polling an existing `(request_id, status_url, response_url)`)."""
        deadline = self._clock() + self._timeout_s
        if resume is not None:
            request_id, status_url, response_url = resume
        else:
            extra_headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
            submit = self._request_json("POST", f"{QUEUE_URL}/{model_id}", payload, deadline, extra_headers)
            status_url = submit.get("status_url") if isinstance(submit, dict) else None
            response_url = submit.get("response_url") if isinstance(submit, dict) else None
            request_id = submit.get("request_id") if isinstance(submit, dict) else None
            if not isinstance(status_url, str) or not isinstance(response_url, str) or not isinstance(request_id, str):
                raise ProviderError("fal submit response missing request_id/status_url/response_url", retryable=False)
            if on_submitted is not None:
                on_submitted(submit)

        while True:
            status = self._request_json("GET", status_url, None, deadline)
            state = status.get("status") if isinstance(status, dict) else None
            if state == "COMPLETED":
                if status.get("error"):
                    raise ProviderError(f"fal request {request_id} failed: {status['error']}", retryable=False)
                return self._request_json("GET", response_url, None, deadline)
            if state not in ("IN_QUEUE", "IN_PROGRESS"):
                raise ProviderError(f"fal request {request_id} reported unknown status {state!r}", retryable=False)
            if self._clock() >= deadline:
                raise ProviderError(
                    f"fal request {request_id} did not complete within {self._timeout_s}s", retryable=True
                )
            self._sleep(self._poll_interval_s)
            if self._clock() >= deadline:
                raise ProviderError(
                    f"fal request {request_id} did not complete within {self._timeout_s}s", retryable=True
                )

    def download(self, url: str, dest: Path, max_bytes: int) -> Path:
        netguard.require_public_https(url)
        deadline = self._clock() + self._timeout_s
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.parent / f"{dest.name}.part"
        while True:
            try:
                with self._client.stream("GET", url) as response:
                    status_code = response.status_code
                    if status_code == 429 or status_code >= 500:
                        if self._clock() >= deadline:
                            raise ProviderError(
                                f"fal download of {url} kept failing with HTTP {status_code}", retryable=True
                            )
                        self._sleep(self._poll_interval_s)
                        continue
                    if status_code >= 400:
                        raise ProviderError(f"fal download of {url} failed with HTTP {status_code}", retryable=False)
                    declared = response.headers.get("Content-Length", "")
                    if declared.isdigit() and int(declared) > max_bytes:
                        raise ProviderError(
                            f"fal download of {url} exceeds {max_bytes} bytes (declared {declared})", retryable=False
                        )
                    written = 0
                    with part.open("wb") as handle:
                        for chunk in response.iter_bytes():
                            written += len(chunk)
                            if written > max_bytes:
                                raise ProviderError(f"fal download of {url} exceeds {max_bytes} bytes", retryable=False)
                            handle.write(chunk)
                    part.replace(dest)
                    return dest
            except httpx.HTTPError as exc:
                part.unlink(missing_ok=True)
                raise ProviderError(f"fal download of {url} failed: {exc}", retryable=True) from exc
            except Exception:
                part.unlink(missing_ok=True)
                raise

    def _auth(self, url: str) -> dict[str, str]:
        # The key goes only to fal's own API hosts; result URLs may point at third-party storage.
        host = urlsplit(url).hostname or ""
        return {"Authorization": f"Key {self._api_key}"} if host == "fal.run" or host.endswith(".fal.run") else {}

    def _request_json(
        self,
        method: str,
        url: str,
        payload: dict[str, Any] | None,
        deadline: float,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        while True:
            try:
                response = self._client.request(
                    method, url, json=payload, headers={**self._auth(url), **(extra_headers or {})}
                )
            except httpx.HTTPError as exc:
                raise ProviderError(f"fal {method} {url} failed: {exc}", retryable=True) from exc
            if response.status_code == 429 or response.status_code >= 500:
                if self._clock() >= deadline:
                    raise ProviderError(
                        f"fal {method} {url} kept failing with HTTP {response.status_code}", retryable=True
                    )
                self._sleep(self._poll_interval_s)
                continue
            if response.status_code >= 400:
                # fal explains auth and billing failures in "detail" (e.g. an exhausted balance).
                try:
                    detail = response.json().get("detail")
                except (ValueError, AttributeError):
                    detail = None
                reason = f": {str(detail)[:200]}" if detail else ""
                raise ProviderError(
                    f"fal {method} {url} failed with HTTP {response.status_code}{reason}", retryable=False
                )
            try:
                return response.json()
            except ValueError as exc:
                raise ProviderError(f"fal {method} {url} returned malformed JSON", retryable=False) from exc


def _fal_input_hash(model: str, payload: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps({"model": model, "payload": payload}, sort_keys=True).encode()).hexdigest()


def _execute_fal_reserved(
    client: FalClient,
    budget: CostBudget,
    reservation: Reservation,
    model: str,
    payload: dict[str, Any],
    cost_usd: float,
) -> tuple[dict[str, Any], Reservation]:
    """Execute or reconcile one reserved fal queue request without double-submitting or double-billing."""
    meta = reservation.provider_meta or {}
    if reservation.reused and reservation.state == "settled":
        cached = meta.get("result")
        if isinstance(cached, dict):
            return cached, reservation
        if reservation.provider_request_id and meta.get("status_url") and meta.get("response_url"):
            result = client.run(
                model,
                payload,
                resume=(reservation.provider_request_id, str(meta["status_url"]), str(meta["response_url"])),
            )
            return result, reservation
        raise ProviderError("fal reservation already settled without recoverable result", retryable=False)

    if reservation.reused and reservation.provider_request_id:
        status_url = meta.get("status_url")
        response_url = meta.get("response_url")
        if not (isinstance(status_url, str) and isinstance(response_url, str)):
            raise ProviderError("fal request missing status/response URLs; reconcile before retrying", retryable=False)
        try:
            result = client.run(model, payload, resume=(reservation.provider_request_id, status_url, response_url))
        except ProviderError as exc:
            if not exc.retryable:
                budget.release(reservation, f"reconciled failed: {exc}"[:100])
            else:
                budget.mark_uncertain(reservation, str(exc)[:100], provider_request_id=reservation.provider_request_id)
            raise
        settled = budget.settle(
            reservation,
            cost_usd,
            provider_request_id=reservation.provider_request_id,
            provider_meta={"result": result},
            note="reconciled on restart",
        )
        return result, settled

    if reservation.reused and reservation.state == "uncertain":
        raise ProviderError(
            "fal request has an unknown outcome without a request id; reconcile before retrying",
            retryable=False,
        )

    submitted: dict[str, str | None] = {"id": None}

    def on_submitted(sub: dict[str, Any]) -> None:
        req_id = str(sub["request_id"])
        submitted["id"] = req_id
        budget.record_request(
            reservation,
            req_id,
            provider_meta={"status_url": sub.get("status_url"), "response_url": sub.get("response_url")},
        )

    try:
        result = client.run(model, payload, idempotency_key=reservation.idempotency_key, on_submitted=on_submitted)
    except ProviderError as exc:
        if submitted["id"] is not None:
            if not exc.retryable:
                budget.release(reservation, str(exc)[:100])
            else:
                budget.mark_uncertain(reservation, str(exc)[:100], provider_request_id=submitted["id"])
        elif not exc.retryable:
            budget.release(reservation, str(exc)[:100])
        raise
    settled = budget.settle(
        reservation,
        cost_usd,
        provider_request_id=submitted["id"],
        provider_meta={"result": result},
    )
    return result, settled


class FalImageProvider:
    name = "fal_image"

    def __init__(
        self,
        client: FalClient,
        budget: CostBudget,
        model: str = "fal-ai/flux/schnell",
        price_per_megapixel: float = 0.003,
        *,
        style: Any | None = None,
        quality_tier: str | None = None,
    ) -> None:
        self._client = client
        self._budget = budget
        self._model = model
        self._price_per_megapixel = price_per_megapixel
        self._style = style
        self._quality_tier = quality_tier

    def fetch(self, query: str, index: int, out_dir: Path, width: int, height: int) -> MediaResult:
        from video_studio.visual_styles import build_fal_image_prompt, model_license

        request_width, request_height = _fit_size(width, height)
        cost = self._price_per_megapixel * (request_width * request_height) / 1_000_000
        prompt = (
            build_fal_image_prompt(query, self._style) if self._style is not None else IMAGE_PROMPT.format(query=query)
        )
        payload = {
            "prompt": prompt,
            "image_size": {"width": request_width, "height": request_height},
            "num_images": 1,
            "enable_safety_checker": True,
        }
        digest = _fal_input_hash(self._model, payload)
        key = self._budget.make_key("fal", "image", index, digest[:16])
        res = self._budget.reserve(
            cost,
            f"fal image {query!r}",
            idempotency_key=key,
            provider="fal",
            model=self._model,
            input_hash=digest,
        )
        result, _settled = _execute_fal_reserved(self._client, self._budget, res, self._model, payload, cost)
        image = (result.get("images") or [None])[0] if isinstance(result, dict) else None
        url = image.get("url") if isinstance(image, dict) else None
        if not isinstance(url, str):
            raise ProviderError("fal image response missing image url", retryable=False)
        content_type = image.get("content_type") if isinstance(image, dict) else None
        extension = IMAGE_EXTENSIONS.get(content_type, "png")
        dest = out_dir / f"fal_image_{index:02d}.{extension}"
        if not dest.exists():
            self._client.download(url, dest, MAX_IMAGE_BYTES)
        style_id = getattr(self._style, "id", None) if self._style is not None else None
        return MediaResult(
            path=dest,
            kind="image",
            provenance=Provenance(
                source=f"fal:{self._model}",
                license=model_license(self._model, "image"),
                url=None,
                author=None,
                provider="fal",
                model=self._model,
                visual_style=style_id,
                quality_tier=self._quality_tier or "standard",
            ),
        )


class FalVideoProvider:
    name = "fal_video"

    def __init__(
        self,
        client: FalClient,
        budget: CostBudget,
        fallback: Any,
        video_scenes: int = 1,
        model: str = "fal-ai/ltx-video",
        price_per_video: float = 0.02,
        *,
        style: Any | None = None,
        quality_tier: str | None = None,
    ) -> None:
        self._client = client
        self._budget = budget
        self._fallback = fallback
        self._video_scenes = video_scenes
        self._model = model
        self._price_per_video = price_per_video
        self._style = style
        self._quality_tier = quality_tier

    def fetch(self, query: str, index: int, out_dir: Path, width: int, height: int) -> MediaResult:
        from video_studio.visual_styles import build_fal_negative_prompt, build_fal_video_prompt, model_license

        if index >= self._video_scenes:
            return self._fallback.fetch(query, index, out_dir, width, height)
        prompt = (
            build_fal_video_prompt(query, self._style) if self._style is not None else VIDEO_PROMPT.format(query=query)
        )
        negative_prompt = (
            build_fal_negative_prompt(self._style, VIDEO_NEGATIVE_PROMPT)
            if self._style is not None
            else VIDEO_NEGATIVE_PROMPT
        )
        payload = {
            "prompt": prompt,
            "negative_prompt": negative_prompt,
        }
        digest = _fal_input_hash(self._model, payload)
        key = self._budget.make_key("fal", "video", index, digest[:16])
        res = self._budget.reserve(
            self._price_per_video,
            f"fal video {query!r}",
            idempotency_key=key,
            provider="fal",
            model=self._model,
            input_hash=digest,
        )
        result, _settled = _execute_fal_reserved(
            self._client, self._budget, res, self._model, payload, self._price_per_video
        )
        video = result.get("video") if isinstance(result, dict) else None
        url = video.get("url") if isinstance(video, dict) else None
        if not isinstance(url, str):
            raise ProviderError("fal video response missing video url", retryable=False)
        dest = out_dir / f"fal_video_{index:02d}.mp4"
        if not dest.exists():
            self._client.download(url, dest, MAX_VIDEO_BYTES)
        style_id = getattr(self._style, "id", None) if self._style is not None else None
        return MediaResult(
            path=dest,
            kind="video",
            provenance=Provenance(
                source=f"fal:{self._model}",
                license=model_license(self._model, "video"),
                url=None,
                author=None,
                provider="fal",
                model=self._model,
                visual_style=style_id,
                quality_tier=self._quality_tier or "standard",
            ),
        )
