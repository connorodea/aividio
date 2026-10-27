"""Replicate Predictions-API media providers: cheap AI images and short vertical clips animated from them.

Defaults (prices checked on replicate.com 2026-10-26; set them with the model ids, since Replicate bills per model):
- images: black-forest-labs/flux-schnell, $0.003 per image (FLUX.1 [schnell] weights and outputs: Apache-2.0)
- video: wan-video/wan-2.2-i2v-fast at 480p, $0.05 per clip (Wan 2.2 weights: Apache-2.0)

A refusal tied to the account (401/402/403: bad token, insufficient credit) marks Replicate unavailable for an hour in
an optional status file, so later requests fail at once and callers go straight to their fallback.
"""

import json
import math
import time
from pathlib import Path
from types import TracebackType
from typing import Any
from urllib.parse import urlsplit

import httpx

from video_studio.providers import netguard
from video_studio.providers.base import MediaResult, ProviderError
from video_studio.providers.budget import CostBudget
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

    def run(self, model: str, inputs: dict[str, Any]) -> Any:
        """Run `model` ("owner/name" for an official model, or "owner/name:version") and return its output."""
        if not self.available():
            reason = self._cooldown().get("reason", "")
            raise ProviderError(f"Replicate is unavailable for now (cooldown): {reason}"[:300], retryable=False)
        deadline = self._clock() + self._timeout_s
        if ":" in model:
            url, body = f"{API_URL}/predictions", {"version": model.split(":", 1)[1], "input": inputs}
        else:
            url, body = f"{API_URL}/models/{model}/predictions", {"input": inputs}
        # Prefer: wait lets fast models (FLUX schnell) answer in the create call; slower ones are polled.
        prediction = self._request_json("POST", url, body, deadline, {"Prefer": "wait=10"})
        while True:
            pid = prediction.get("id", "?")
            status = prediction.get("status")
            if status == "succeeded":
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
                raise ProviderError(f"Replicate {method} {url} returned malformed JSON", retryable=False) from exc
            if not isinstance(data, dict):
                raise ProviderError(f"Replicate {method} {url} returned an unexpected body", retryable=False)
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
        self._budget.charge(self.price, f"replicate image {query!r}")
        output = self._client.run(self._model, image_inputs(IMAGE_PROMPT.format(query=query), width, height, 1))
        urls = output_urls(output)
        if not urls:
            raise ProviderError("Replicate image prediction returned no image", retryable=False)
        dest = out_dir / f"replicate_image_{index:02d}.{_extension(urls[0], 'jpg')}"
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
        inputs: dict[str, Any] = {"prompt": VIDEO_PROMPT.format(query=query)}
        if self._mode == "image":
            # Never pay for a still whose clip would not fit the budget.
            if not self._budget.can_afford(self._price + self._images.price):
                self._budget.charge(self._price + self._images.price, f"replicate video {query!r}")  # raises
            _path, image_url = self._images.render(query, index, out_dir, width, height)
            inputs["image"] = image_url
        self._budget.charge(self._price, f"replicate video {query!r}")
        urls = output_urls(self._client.run(self._model, inputs))
        if not urls:
            raise ProviderError("Replicate video prediction returned no video", retryable=False)
        dest = out_dir / f"replicate_video_{index:02d}.mp4"
        self._client.download(urls[0], dest, MAX_VIDEO_BYTES)
        return MediaResult(
            path=dest,
            kind="video",
            provenance=Provenance(source=f"replicate:{self._model}", license=VIDEO_LICENSE, url=None, author=None),
        )
