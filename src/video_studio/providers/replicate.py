"""Replicate Predictions-API media providers: cheap AI images and short vertical clips animated from them.

Defaults (prices checked on replicate.com 2026-10-26; set them with the model ids, since Replicate bills per model):
- images: black-forest-labs/flux-schnell, $0.003 per image (FLUX.1 [schnell] weights and outputs: Apache-2.0)
- video: wan-video/wan-2.2-i2v-fast at 480p, $0.05 per clip (Wan 2.2 weights: Apache-2.0)

A refusal tied to the account (401/402/403: bad token, insufficient credit) marks Replicate unavailable for an hour in
an optional status file, so later requests fail at once and callers go straight to their fallback.
"""

import hashlib
import json
import math
import time
from collections.abc import Callable
from pathlib import Path
from types import TracebackType
from typing import Any
from urllib.parse import urlsplit

import httpx

from video_studio.providers import netguard
from video_studio.providers.base import MediaResult, ProviderError
from video_studio.providers.budget import CostBudget, ReconcileOutcome, Reservation
from video_studio.timeline import Provenance

API_URL = "https://api.replicate.com/v1"
API_HOST = "api.replicate.com"
MAX_IMAGE_BYTES = 50 * 1024 * 1024
MAX_VIDEO_BYTES = 200 * 1024 * 1024
COOLDOWN_S = 3600
ACCOUNT_REFUSALS = (401, 402, 403)

IMAGE_PROMPT = "{query}, vertical 9:16 photograph, natural light, high detail, no text, no watermark"
VIDEO_PROMPT = "{query}, smooth slow camera motion, natural movement, high detail, no text, no watermark"

IMAGE_LICENSE = "AI-generated; FLUX.1 [schnell] Apache-2.0 (via Replicate)"
VIDEO_LICENSE = "AI-generated; Wan 2.2 Apache-2.0 (via Replicate)"

# Aspect ratios FLUX models on Replicate accept.
ASPECT_RATIOS = ("1:1", "16:9", "21:9", "3:2", "2:3", "4:5", "5:4", "3:4", "4:3", "9:16", "9:21")


def aspect_ratio(width: int, height: int) -> str:
    """The supported aspect ratio closest to width:height."""
    target = math.log(width / height)

    def distance(ratio: str) -> float:
        w, h = ratio.split(":")
        return abs(math.log(int(w) / int(h)) - target)

    return min(ASPECT_RATIOS, key=distance)


def output_urls(output: Any) -> list[str]:
    """Prediction output as a list of URLs: models return a URL string, a list of them, or a dict holding them."""
    if isinstance(output, str):
        return [output]
    if isinstance(output, list):
        return [u for u in output if isinstance(u, str)]
    if isinstance(output, dict):
        return [u for v in output.values() for u in output_urls(v)]
    return []


def _extension(url: str, default: str) -> str:
    suffix = Path(urlsplit(url).path).suffix.lstrip(".").lower()
    return {"jpeg": "jpg"}.get(suffix, suffix) if suffix in ("jpg", "jpeg", "png", "webp", "mp4") else default


class ReplicateClient:
    """Minimal Replicate client: create a prediction, poll it until it settles, stream the output files."""

    def __init__(
        self,
        api_token: str,
        client: httpx.Client | None = None,
        poll_interval_s: float = 1.0,
        timeout_s: float = 300.0,
        sleep=time.sleep,
        clock=time.monotonic,
        status_file: Path | None = None,
        wall_clock=time.time,
    ) -> None:
        self._token = api_token
        self._poll_interval_s = poll_interval_s
        self._timeout_s = timeout_s
        self._sleep = sleep
        self._clock = clock
        self._wall_clock = wall_clock
        self._status = status_file
        self._owns_client = client is None
        if client is None:
            client = httpx.Client(timeout=httpx.Timeout(60.0, connect=10.0))
        self._client = client

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "ReplicateClient":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    # --- availability -------------------------------------------------------------------------------------------

    def _cooldown(self) -> dict[str, Any]:
        if self._status is None or not self._status.exists():
            return {}
        try:
            data = json.loads(self._status.read_text())
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def available(self) -> bool:
        """False for an hour after Replicate refused the account (bad token, insufficient credit)."""
        return self._wall_clock() > float(self._cooldown().get("unavailable_until", 0))

    def _mark_unavailable(self, reason: str) -> None:
        if self._status is None:
            return
        self._status.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._status.with_suffix(".tmp")
        tmp.write_text(json.dumps({"unavailable_until": self._wall_clock() + COOLDOWN_S, "reason": reason[:300]}))
        tmp.replace(self._status)

    # --- predictions --------------------------------------------------------------------------------------------

    def get_prediction(self, prediction_id: str) -> dict[str, Any]:
        """Fetch an existing prediction by ID for restart reconciliation without creating a new one."""
        deadline = self._clock() + self._timeout_s
        return self._request_json("GET", f"{API_URL}/predictions/{prediction_id}", None, deadline)

    def probe_prediction(self, prediction_id: str, *, price_usd: float) -> ReconcileOutcome:
        """Inspect an interrupted Replicate prediction and map it to a reconciliation outcome."""
        try:
            prediction = self.get_prediction(prediction_id)
        except ProviderError as exc:
            if "HTTP 404" in str(exc):
                return ReconcileOutcome(
                    status="failed_unbilled",
                    provider_request_id=prediction_id,
                    note="prediction not found on Replicate",
                )
            return ReconcileOutcome(status="unknown", provider_request_id=prediction_id, note=str(exc)[:100])
        status = prediction.get("status")
        if status == "succeeded":
            urls = output_urls(prediction.get("output"))
            return ReconcileOutcome(
                status="succeeded",
                actual_usd=price_usd,
                provider_request_id=prediction_id,
                provider_meta={"status": "succeeded", "output_urls": urls},
                payload=urls,
                note="reconciled from Replicate prediction",
            )
        if status in ("starting", "processing"):
            return ReconcileOutcome(
                status="in_progress",
                provider_request_id=prediction_id,
                provider_meta={"status": status, "get_url": (prediction.get("urls") or {}).get("get")},
            )
        if status in ("failed", "canceled", "aborted"):
            return ReconcileOutcome(
                status="failed_unbilled",
                provider_request_id=prediction_id,
                provider_meta={"status": status, "error": str(prediction.get("error") or status)[:200]},
                note=f"replicate prediction {status}",
            )
        return ReconcileOutcome(
            status="unknown",
            provider_request_id=prediction_id,
            note=f"unknown replicate status {status!r}",
        )

    def run(
        self,
        model: str,
        inputs: dict[str, Any],
        *,
        idempotency_key: str | None = None,
        on_prediction_created: Callable[[dict[str, Any]], None] | None = None,
        on_prediction_completed: Callable[[dict[str, Any]], None] | None = None,
        resume_prediction_id: str | None = None,
    ) -> Any:
        """Run `model` ("owner/name" for an official model, or "owner/name:version") and return its output.

        When `resume_prediction_id` is supplied, polls the existing prediction instead of issuing a second POST.
        """
        if not self.available():
            reason = self._cooldown().get("reason", "")
            raise ProviderError(f"Replicate is unavailable for now (cooldown): {reason}"[:300], retryable=False)
        deadline = self._clock() + self._timeout_s
        if resume_prediction_id is not None:
            prediction = self._request_json("GET", f"{API_URL}/predictions/{resume_prediction_id}", None, deadline)
        else:
            if ":" in model:
                url, body = f"{API_URL}/predictions", {"version": model.split(":", 1)[1], "input": inputs}
            else:
                url, body = f"{API_URL}/models/{model}/predictions", {"input": inputs}
            headers = {"Prefer": "wait=10"}
            if idempotency_key:
                # Replicate's HTTP API does not guarantee server-side Idempotency-Key deduplication on
                # POST /v1/predictions (verified against official docs 2026-12-12); this header is sent only
                # for traceability. Callers MUST NOT blindly re-POST after a pre-ID timeout/5xx/crash.
                headers["Idempotency-Key"] = idempotency_key
            # Prefer: wait lets fast models (FLUX schnell) answer in the create call; slower ones are polled.
            prediction = self._request_json("POST", url, body, deadline, headers)
            if not prediction.get("id"):
                raise ProviderError(
                    "Replicate POST response missing prediction id; outcome unknown",
                    retryable=True,
                )
            if on_prediction_created is not None:
                on_prediction_created(prediction)
        while True:
            pid = prediction.get("id", "?")
            status = prediction.get("status")
            if status == "succeeded":
                if on_prediction_completed is not None:
                    on_prediction_completed(prediction)
                return prediction.get("output")
            if status in ("failed", "canceled", "aborted"):
                error = str(prediction.get("error") or status)[:300]
                raise ProviderError(f"Replicate prediction {pid} {status}: {error}", retryable=False)
            if status not in ("starting", "processing"):
                raise ProviderError(f"Replicate prediction {pid} reported unknown status {status!r}", retryable=False)
            get_url = (prediction.get("urls") or {}).get("get")
            if not isinstance(get_url, str) or urlsplit(get_url).hostname != API_HOST:
                raise ProviderError(f"Replicate prediction {pid} has no usable status URL", retryable=False)
            if self._clock() >= deadline:
                self._cancel(prediction)
                raise ProviderError(
                    f"Replicate prediction {pid} did not finish within {self._timeout_s}s", retryable=True
                )
            self._sleep(self._poll_interval_s)
            prediction = self._request_json("GET", get_url, None, deadline)

    def _cancel(self, prediction: dict[str, Any]) -> None:
        """Best effort: stop paying for a prediction nobody will wait for."""
        cancel_url = (prediction.get("urls") or {}).get("cancel")
        if not isinstance(cancel_url, str) or urlsplit(cancel_url).hostname != API_HOST:
            return
        try:
            self._client.post(cancel_url, headers=self._auth(cancel_url))
        except httpx.HTTPError:
            pass

    def _auth(self, url: str) -> dict[str, str]:
        # The token goes only to Replicate's API host; output files are served from replicate.delivery.
        return {"Authorization": f"Bearer {self._token}"} if urlsplit(url).hostname == API_HOST else {}

    def _request_json(
        self,
        method: str,
        url: str,
        payload: dict[str, Any] | None,
        deadline: float,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        while True:
            try:
                response = self._client.request(
                    method, url, json=payload, headers={**self._auth(url), **(headers or {})}
                )
            except httpx.HTTPError as exc:
                raise ProviderError(f"Replicate {method} {url} failed: {exc}", retryable=True) from exc
            code = response.status_code
            if code == 429 or code >= 500:
                if method == "POST" and code >= 500:
                    raise ProviderError(f"Replicate POST outcome unknown after HTTP {code}", retryable=True)
                if self._clock() >= deadline:
                    raise ProviderError(f"Replicate {method} {url} kept failing with HTTP {code}", retryable=True)
                retry_after = response.headers.get("Retry-After", "")
                wait = float(retry_after) if retry_after.replace(".", "", 1).isdigit() else self._poll_interval_s
                self._sleep(min(max(wait, self._poll_interval_s), 30.0))
                continue
            if code >= 400:
                # Replicate explains failures in "detail" (e.g. "You have insufficient credit to run this model").
                try:
                    body = response.json()
                    detail = body.get("detail") or body.get("title") if isinstance(body, dict) else None
                except ValueError:
                    detail = None
                message = f"Replicate {method} {url} failed with HTTP {code}" + (
                    f": {str(detail)[:200]}" if detail else ""
                )
                if code in ACCOUNT_REFUSALS:
                    self._mark_unavailable(message)
                raise ProviderError(message, retryable=False)
            try:
                data = response.json()
            except ValueError as exc:
                raise ProviderError(
                    f"Replicate {method} {url} returned malformed JSON", retryable=method == "POST"
                ) from exc
            if not isinstance(data, dict):
                raise ProviderError(f"Replicate {method} {url} returned an unexpected body", retryable=method == "POST")
            return data

    def download(self, url: str, dest: Path, max_bytes: int) -> Path:
        netguard.require_public_https(url)
        deadline = self._clock() + self._timeout_s
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.parent / f"{dest.name}.part"
        while True:
            try:
                with self._client.stream("GET", url, headers=self._auth(url)) as response:
                    code = response.status_code
                    if code == 429 or code >= 500:
                        if self._clock() >= deadline:
                            raise ProviderError(
                                f"Replicate download of {url} kept failing with HTTP {code}", retryable=True
                            )
                        self._sleep(self._poll_interval_s)
                        continue
                    if code >= 400:
                        raise ProviderError(f"Replicate download of {url} failed with HTTP {code}", retryable=False)
                    declared = response.headers.get("Content-Length", "")
                    if declared.isdigit() and int(declared) > max_bytes:
                        raise ProviderError(
                            f"Replicate download of {url} exceeds {max_bytes} bytes (declared {declared})",
                            retryable=False,
                        )
                    written = 0
                    with part.open("wb") as handle:
                        for chunk in response.iter_bytes():
                            written += len(chunk)
                            if written > max_bytes:
                                raise ProviderError(
                                    f"Replicate download of {url} exceeds {max_bytes} bytes", retryable=False
                                )
                            handle.write(chunk)
                    part.replace(dest)
                    return dest
            except httpx.HTTPError as exc:
                part.unlink(missing_ok=True)
                raise ProviderError(f"Replicate download of {url} failed: {exc}", retryable=True) from exc
            except Exception:
                part.unlink(missing_ok=True)
                raise


def image_inputs(prompt: str, width: int, height: int, n: int) -> dict[str, Any]:
    """FLUX-style text-to-image inputs (flux-schnell, flux-dev and similar Replicate models accept these)."""
    return {
        "prompt": prompt,
        "aspect_ratio": aspect_ratio(width, height),
        "num_outputs": n,
        "output_format": "jpg",
    }


def _input_hash(model: str, inputs: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps({"model": model, "inputs": inputs}, sort_keys=True).encode()).hexdigest()


def _execute_replicate_reserved(
    client: ReplicateClient,
    budget: CostBudget,
    reservation: Reservation,
    model: str,
    inputs: dict[str, Any],
    price_usd: float,
) -> tuple[list[str], Reservation]:
    """Execute or reconcile one reserved Replicate prediction without double-dispatching or double-billing."""
    if reservation.reused and reservation.state == "settled":
        cached = (reservation.provider_meta or {}).get("output_urls")
        if isinstance(cached, list) and cached:
            return [str(u) for u in cached], reservation
        if reservation.provider_request_id:
            output = client.run(model, inputs, resume_prediction_id=reservation.provider_request_id)
            urls = output_urls(output)
            if urls:
                return urls, reservation
        raise ProviderError("Replicate reservation already settled without recoverable output", retryable=False)

    if reservation.reused and reservation.provider_request_id:
        pid = reservation.provider_request_id
        try:
            output = client.run(model, inputs, resume_prediction_id=pid)
        except ProviderError as exc:
            if not exc.retryable:
                budget.release(reservation, f"reconciled failed: {exc}"[:100])
            else:
                budget.mark_uncertain(reservation, str(exc)[:100], provider_request_id=pid)
            raise
        urls = output_urls(output)
        if not urls:
            budget.mark_uncertain(reservation, "prediction returned no output", provider_request_id=pid)
            raise ProviderError("Replicate prediction returned no output", retryable=False)
        settled = budget.settle(
            reservation,
            price_usd,
            provider_request_id=pid,
            provider_meta={"output_urls": urls},
            note="reconciled on restart",
        )
        return urls, settled

    if reservation.reused and reservation.state in ("reserved", "uncertain"):
        budget.mark_uncertain(reservation, "interrupted dispatch without a prediction id")
        raise ProviderError(
            "Replicate request has an unknown outcome without a prediction id; reconcile before retrying",
            retryable=False,
        )

    created: dict[str, str | None] = {"id": None}

    def on_created(pred: dict[str, Any]) -> None:
        pid = str(pred["id"])
        created["id"] = pid
        budget.record_request(
            reservation,
            pid,
            provider_meta={"status": pred.get("status"), "get_url": (pred.get("urls") or {}).get("get")},
        )

    try:
        output = client.run(
            model,
            inputs,
            idempotency_key=reservation.idempotency_key,
            on_prediction_created=on_created,
        )
    except ProviderError as exc:
        if created["id"] is not None:
            if not exc.retryable:
                budget.release(reservation, str(exc)[:100])
            else:
                budget.mark_uncertain(reservation, str(exc)[:100], provider_request_id=created["id"])
        elif not exc.retryable:
            budget.release(reservation, str(exc)[:100])
        else:
            budget.mark_uncertain(
                reservation,
                "dispatch failed before prediction id; reconcile before retrying",
                provider_meta={"dispatch_error": str(exc)[:200]},
            )
        raise
    urls = output_urls(output)
    if not urls:
        budget.mark_uncertain(reservation, "prediction returned no output", provider_request_id=created["id"])
        raise ProviderError("Replicate prediction returned no output", retryable=False)
    settled = budget.settle(
        reservation,
        price_usd,
        provider_request_id=created["id"],
        provider_meta={"output_urls": urls},
    )
    return urls, settled


class ReplicateImageProvider:
    """Text-to-image MediaProvider for the one-shot pipeline: one image per scene."""

    name = "replicate_image"

    def __init__(
        self,
        client: ReplicateClient,
        budget: CostBudget,
        model: str = "black-forest-labs/flux-schnell",
        price_per_image: float = 0.003,
    ) -> None:
        self._client = client
        self._budget = budget
        self._model = model
        self.price = price_per_image

    def render(self, query: str, index: int, out_dir: Path, width: int, height: int) -> tuple[Path, str]:
        """Generate and download one image; returns its local path and its Replicate output URL."""
        inputs = image_inputs(IMAGE_PROMPT.format(query=query), width, height, 1)
        digest = _input_hash(self._model, inputs)
        key = self._budget.make_key("replicate", "image", index, digest[:16])
        res = self._budget.reserve(
            self.price,
            f"replicate image {query!r}",
            idempotency_key=key,
            provider="replicate",
            model=self._model,
            input_hash=digest,
        )
        urls, _settled = _execute_replicate_reserved(self._client, self._budget, res, self._model, inputs, self.price)
        dest = out_dir / f"replicate_image_{index:02d}.{_extension(urls[0], 'jpg')}"
        if not dest.exists():
            self._client.download(urls[0], dest, MAX_IMAGE_BYTES)
        return dest, urls[0]

    def fetch(self, query: str, index: int, out_dir: Path, width: int, height: int) -> MediaResult:
        path, _url = self.render(query, index, out_dir, width, height)
        return MediaResult(
            path=path,
            kind="image",
            provenance=Provenance(source=f"replicate:{self._model}", license=IMAGE_LICENSE, url=None, author=None),
        )


class ReplicateVideoProvider:
    """Short clips for the first `video_scenes` scenes: a FLUX still animated by an image-to-video model ("image"
    mode), or text-to-video ("text" mode). Later scenes go to `fallback`."""

    name = "replicate_video"

    def __init__(
        self,
        client: ReplicateClient,
        budget: CostBudget,
        images: ReplicateImageProvider,
        fallback: Any,
        video_scenes: int = 1,
        model: str = "wan-video/wan-2.2-i2v-fast",
        price_per_video: float = 0.05,
        mode: str = "image",
    ) -> None:
        self._client = client
        self._budget = budget
        self._images = images
        self._fallback = fallback
        self._video_scenes = video_scenes
        self._model = model
        self._price = price_per_video
        self._mode = mode

    def fetch(self, query: str, index: int, out_dir: Path, width: int, height: int) -> MediaResult:
        if index >= self._video_scenes:
            return self._fallback.fetch(query, index, out_dir, width, height)
        prompt = VIDEO_PROMPT.format(query=query)
        inputs: dict[str, Any] = {"prompt": prompt}
        if self._mode == "image":
            # Reserve the video clip atomically under _lock_scope BEFORE paying for the still, so a video
            # whose clip does not fit the budget never spends money on an orphaned still (no read-then-write check).
            pre_digest = _input_hash(
                self._model,
                {
                    "prompt": prompt,
                    "mode": "image",
                    "image_model": self._images._model,
                    "query": query,
                    "width": width,
                    "height": height,
                },
            )
            key = self._budget.make_key("replicate", "video", index, pre_digest[:16])
            res = self._budget.reserve(
                self._price,
                f"replicate video {query!r}",
                idempotency_key=key,
                provider="replicate",
                model=self._model,
                input_hash=pre_digest,
            )
            try:
                _path, image_url = self._images.render(query, index, out_dir, width, height)
            except Exception as exc:
                if not res.reused and res.state == "reserved" and not res.provider_request_id:
                    self._budget.release(res, f"still failed before video dispatch: {exc}"[:100])
                raise
            inputs["image"] = image_url
        else:
            digest = _input_hash(self._model, inputs)
            key = self._budget.make_key("replicate", "video", index, digest[:16])
            res = self._budget.reserve(
                self._price,
                f"replicate video {query!r}",
                idempotency_key=key,
                provider="replicate",
                model=self._model,
                input_hash=digest,
            )
        urls, _settled = _execute_replicate_reserved(self._client, self._budget, res, self._model, inputs, self._price)
        dest = out_dir / f"replicate_video_{index:02d}.mp4"
        if not dest.exists():
            self._client.download(urls[0], dest, MAX_VIDEO_BYTES)
        return MediaResult(
            path=dest,
            kind="video",
            provenance=Provenance(source=f"replicate:{self._model}", license=VIDEO_LICENSE, url=None, author=None),
        )
