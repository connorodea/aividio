"""Direct OpenAI image generator (DALL-E 3 / GPT Image) for scene visuals and thumbnails."""

from __future__ import annotations

import base64
import hashlib
import os
import tempfile
from pathlib import Path
from typing import Any

import httpx

from video_studio.providers import netguard
from video_studio.providers.base import MediaResult, ProviderError
from video_studio.providers.budget import CostEstimate, estimate_model_cost
from video_studio.timeline import Provenance

IMAGES_URL = "https://api.openai.com/v1/images/generations"
MODELS_URL = "https://api.openai.com/v1/models"
DEFAULT_MODEL = "gpt-image-1"
# All legacy OpenAI image models (dall-e-3, gpt-image-1, gpt-image-1-mini, gpt-image-1.5) were retired in 2026.
# Keep APPROVED_MODELS empty until an approved replacement model and verified pricing contract are added.
APPROVED_MODELS: frozenset[str] = frozenset()
RETIRED_MODELS: frozenset[str] = frozenset({"dall-e-3", "gpt-image-1", "gpt-image-1-mini", "gpt-image-1.5"})
MODELS = APPROVED_MODELS | RETIRED_MODELS


def is_model_supported(model: str | None) -> bool:
    """True only when `model` is an approved, non-retired OpenAI image model."""
    return (model or "").strip() in APPROVED_MODELS


def retired_model_reason(model: str | None) -> str:
    """Human-readable unavailability reason for a retired or unapproved OpenAI image model."""
    cleaned = (model or "").strip() or DEFAULT_MODEL
    if cleaned in RETIRED_MODELS:
        return (
            f"openai image: model {cleaned!r} is retired and unavailable; "
            "use free stock or another configured AI image provider"
        )
    return f"openai image: model {cleaned!r} is not in the approved supported model list"


QUALITIES = frozenset({"auto", "low", "medium", "high", "standard", "hd"})
GPT_IMAGE_QUALITIES = frozenset({"auto", "low", "medium", "high"})
DALLE3_QUALITIES = frozenset({"standard", "hd"})
STYLES = frozenset({"vivid", "natural"})
MAX_IMAGE_BYTES = 32 * 1024 * 1024

GPT_IMAGE_SIZE_MAP: dict[str, str] = {
    "1024x1024": "1024x1024",
    "1536x1024": "1536x1024",
    "1024x1536": "1024x1536",
    "1280x720": "1536x1024",
    "1920x1080": "1536x1024",
    "1792x1024": "1536x1024",
    "720x1280": "1024x1536",
    "1080x1920": "1024x1536",
    "1024x1792": "1024x1536",
    "1080x1080": "1024x1024",
}

DALLE3_SIZE_MAP: dict[str, str] = {
    "1024x1024": "1024x1024",
    "1792x1024": "1792x1024",
    "1024x1792": "1024x1792",
    "1536x1024": "1792x1024",
    "1024x1536": "1024x1792",
    "1280x720": "1792x1024",
    "1920x1080": "1792x1024",
    "720x1280": "1024x1792",
    "1080x1920": "1024x1792",
    "1080x1080": "1024x1024",
}

SIZE_MAP = GPT_IMAGE_SIZE_MAP


def resolve_image_size(size: str, *, model: str = DEFAULT_MODEL) -> str:
    """Map a requested WxH size string to the closest supported canvas size for `model`."""
    is_dalle3 = model == "dall-e-3"
    size_map = DALLE3_SIZE_MAP if is_dalle3 else GPT_IMAGE_SIZE_MAP
    landscape = "1792x1024" if is_dalle3 else "1536x1024"
    portrait = "1024x1792" if is_dalle3 else "1024x1536"
    cleaned = (size or "").strip().lower()
    if cleaned in size_map:
        return size_map[cleaned]
    if "x" in cleaned:
        parts = cleaned.split("x", 1)
        try:
            w, h = int(parts[0]), int(parts[1])
            if w > 0 and h > 0:
                if w > h:
                    return landscape
                if h > w:
                    return portrait
                return "1024x1024"
        except ValueError:
            pass
    return landscape


def resolve_dalle_size(size: str, *, model: str = DEFAULT_MODEL) -> str:
    """Backward-compatible alias for `resolve_image_size`."""
    return resolve_image_size(size, model=model)


def resolve_image_quality(quality: str, *, model: str = DEFAULT_MODEL) -> str:
    """Normalize quality values for the selected OpenAI image model."""
    cleaned = (quality or "").strip().lower()
    if cleaned not in QUALITIES:
        raise ProviderError(f"openai image: quality must be one of {sorted(QUALITIES)}", retryable=False)
    if model == "dall-e-3":
        if cleaned in DALLE3_QUALITIES:
            return cleaned
        return "hd" if cleaned == "high" else "standard"
    if cleaned in GPT_IMAGE_QUALITIES:
        return cleaned
    return "high" if cleaned == "hd" else "medium"


class OpenAIImageProvider:
    """Generate pictures and thumbnails directly through OpenAI's Images API."""

    name = "dalle"

    def __init__(
        self,
        api_key: str,
        *,
        model: str = DEFAULT_MODEL,
        quality: str = "medium",
        style: str = "vivid",
        client: httpx.Client | None = None,
    ) -> None:
        self._api_key = api_key
        if model not in (APPROVED_MODELS | RETIRED_MODELS):
            supported_str = (
                ", ".join(sorted(APPROVED_MODELS)) if APPROVED_MODELS else "none (all legacy models retired)"
            )
            raise ProviderError(
                f"openai image: unsupported model {model!r}; supported: {supported_str}",
                retryable=False,
            )
        normalized_quality = resolve_image_quality(quality, model=model)
        if style not in STYLES:
            raise ProviderError(f"openai image: style must be one of {sorted(STYLES)}", retryable=False)
        self.model = model
        self.quality = normalized_quality
        self.style = style
        self._client = client
        self._model_available: bool | None = None

    def estimate_cost(self, size: str = "1280x720", *, quality: str | None = None) -> CostEstimate:
        if not is_model_supported(self.model):
            return CostEstimate(
                estimated_usd=None,
                provider="openai",
                model=self.model,
                unit="image",
                quantity=1.0,
                unit_price_usd=None,
                reason=retired_model_reason(self.model),
            )
        resolved = resolve_image_size(size, model=self.model)
        eff_quality = resolve_image_quality(quality or self.quality, model=self.model)
        return estimate_model_cost(
            "openai",
            self.model,
            quantity=1.0,
            expected_unit="image",
            resolution=f"{resolved}:{eff_quality}",
        )

    def verify_model_available(self, *, force: bool = False) -> bool:
        """Check whether the configured OpenAI image model is accessible to the API key before spending."""
        if not is_model_supported(self.model):
            self._model_available = False
            return False
        if not force and self._model_available is not None:
            return self._model_available
        if not self._api_key or not self._api_key.strip():
            raise ProviderError("openai image: VS_OPENAI_API_KEY is not set", retryable=False)
        owns = self._client is None
        http = self._client or httpx.Client(timeout=httpx.Timeout(15.0, connect=10.0), follow_redirects=False)
        try:
            response = http.get(
                f"{MODELS_URL}/{self.model}",
                headers={"Authorization": f"Bearer {self._api_key.strip()}"},
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            raise ProviderError("openai image: model availability check failed", retryable=True) from exc
        finally:
            if owns:
                http.close()
        if response.status_code == 200:
            self._model_available = True
            return True
        if response.status_code in (404, 410):
            self._model_available = False
            return False
        retryable = response.status_code == 429 or response.status_code >= 500
        raise ProviderError(f"openai image: model check returned HTTP {response.status_code}", retryable=retryable)

    def generate(
        self,
        prompt: str,
        *,
        size: str = "1280x720",
        quality: str | None = None,
        style: str | None = None,
        output_path: Path | None = None,
        verify_model: bool = True,
    ) -> MediaResult:
        """Generate a single image (scene visual or thumbnail) and save it atomically."""
        if not isinstance(prompt, str) or not prompt.strip():
            raise ProviderError("openai image: prompt must not be empty", retryable=False)
        if not self._api_key or not self._api_key.strip():
            raise ProviderError("openai image: VS_OPENAI_API_KEY is not set", retryable=False)
        eff_quality = resolve_image_quality(quality or self.quality, model=self.model)
        eff_style = style or self.style
        if eff_style not in STYLES:
            raise ProviderError(f"openai image: style must be one of {sorted(STYLES)}", retryable=False)
        if not is_model_supported(self.model):
            raise ProviderError(retired_model_reason(self.model), retryable=False)
        if verify_model and not self.verify_model_available():
            raise ProviderError(
                f"openai image: model {self.model!r} is not available on this account",
                retryable=False,
            )

        resolved_size = resolve_image_size(size, model=self.model)
        body: dict[str, Any] = {
            "model": self.model,
            "prompt": prompt.strip(),
            "n": 1,
            "size": resolved_size,
            "quality": eff_quality,
        }
        if self.model == "dall-e-3":
            body["style"] = eff_style
            body["response_format"] = "b64_json"

        owns = self._client is None
        http = self._client or httpx.Client(timeout=httpx.Timeout(120.0, connect=10.0), follow_redirects=False)
        try:
            payload = self._post_with_retry(http, body)
            img_bytes = self._extract_image_bytes(http, payload)
        finally:
            if owns:
                http.close()

        # Verify valid raster image (format, dimensions, full decode) before writing to disk.
        netguard.verify_image_bytes(img_bytes, label="openai image")

        if output_path is None:
            digest = hashlib.sha256(f"{self.model}:{resolved_size}:{prompt}".encode()).hexdigest()[:12]
            out_dir = Path(tempfile.gettempdir()) / "video_studio" / "dalle"
            out_dir.mkdir(parents=True, exist_ok=True)
            target = out_dir / f"dalle_{digest}.png"
        else:
            target = Path(output_path)
            target.parent.mkdir(parents=True, exist_ok=True)

        tmp_fd, tmp_name = tempfile.mkstemp(prefix=".dalle-", suffix=".png", dir=target.parent)
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(tmp_fd, "wb") as handle:
                handle.write(img_bytes)
            os.replace(tmp_path, target)
        finally:
            tmp_path.unlink(missing_ok=True)

        return MediaResult(
            path=target,
            kind="image",
            provenance=Provenance(
                source="openai",
                license=f"AI-generated; OpenAI {self.model}",
                url=None,
                author=None,
            ),
        )

    def fetch(self, query: str, index: int, out_dir: Path, width: int, height: int) -> MediaResult:
        """MediaProvider interface: generate an image sized to (width, height) into `out_dir`."""
        target = Path(out_dir) / f"dalle_{index:03d}.png"
        return self.generate(query, size=f"{width}x{height}", output_path=target)

    def _post_with_retry(self, http: httpx.Client, body: dict[str, Any]) -> dict[str, Any]:
        for attempt in range(2):
            try:
                response = http.post(
                    IMAGES_URL,
                    headers={"Authorization": f"Bearer {self._api_key.strip()}"},
                    json=body,
                    follow_redirects=False,
                )
            except httpx.HTTPError as exc:
                raise ProviderError("openai image: request failed", retryable=True) from exc
            if response.status_code in (429, 500, 502, 503, 504):
                if attempt == 0:
                    continue
                raise ProviderError(f"openai image: HTTP {response.status_code}", retryable=True)
            if response.status_code != 200:
                raise ProviderError(f"openai image: HTTP {response.status_code}", retryable=False)
            try:
                payload = response.json()
            except ValueError as exc:
                raise ProviderError("openai image: malformed JSON response", retryable=False) from exc
            if not isinstance(payload, dict) or not isinstance(payload.get("data"), list) or not payload["data"]:
                raise ProviderError("openai image: response missing image data", retryable=False)
            return payload
        raise ProviderError("openai image: request failed after retry", retryable=True)

    def _extract_image_bytes(self, http: httpx.Client, payload: dict[str, Any]) -> bytes:
        first = payload["data"][0]
        if not isinstance(first, dict):
            raise ProviderError("openai image: malformed image item", retryable=False)
        b64 = first.get("b64_json")
        if isinstance(b64, str) and b64:
            try:
                raw = base64.b64decode(b64, validate=True)
            except ValueError as exc:
                raise ProviderError("openai image: invalid base64 payload", retryable=False) from exc
            if len(raw) > MAX_IMAGE_BYTES:
                raise ProviderError("openai image: decoded image exceeds size limit", retryable=False)
            return raw

        url = first.get("url")
        if not isinstance(url, str) or not url:
            raise ProviderError("openai image: response missing both b64_json and url", retryable=False)
        return netguard.download_public_https_bytes(
            url,
            max_bytes=MAX_IMAGE_BYTES,
            client=http,
            label="openai image download",
        )
