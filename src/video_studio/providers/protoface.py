"""HappyWan's hosted run API. Prices are read from the model catalog before dispatch."""

from __future__ import annotations

import base64
import json
import re
import time
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal, DecimalException
from pathlib import Path
from tempfile import TemporaryFile
from typing import Any

import httpx

from video_studio.providers.base import ProviderError
from video_studio.providers.budget import CostBudget
from video_studio.providers.netguard import download_public_https_to_file

MODEL = "alibaba/happywan"
API = "https://api.protoface.com/v1"
RUN_ID = re.compile(r"run_[A-Za-z0-9_-]{1,150}")
CENT = Decimal("0.01")


@dataclass(frozen=True)
class MediaInput:
    path: Path
    mime: str
    seconds: Decimal = Decimal(0)


def _json_parts(value: Any) -> Iterator[bytes]:
    """Write one-off data URIs in base64-aligned chunks. A mixed-reference run can contain large clips."""
    if isinstance(value, MediaInput):
        yield f'"data:{value.mime};base64,'.encode()
        with value.path.open("rb") as source:
            while chunk := source.read(3 * 64 * 1024):
                yield base64.b64encode(chunk)
        yield b'"'
    elif isinstance(value, (dict, list)):
        obj = isinstance(value, dict)
        yield b"{" if obj else b"["
        for n, (key, item) in enumerate(value.items() if obj else enumerate(value)):
            if n:
                yield b","
            if obj:
                yield json.dumps(key).encode() + b":"
            yield from _json_parts(item)
        yield b"}" if obj else b"]"
    else:
        yield json.dumps(value, allow_nan=False).encode()


def _rate(value: Any) -> Decimal:
    rate = Decimal(str(value))
    if not rate.is_finite() or rate <= 0:
        raise ValueError("invalid rate")
    return rate


def estimate_usd(pricing: dict, payload: dict) -> Decimal:
    """Use standard rates even with economy requested, since the discount is conditional."""
    resolution = payload["resolution"]
    operation = payload["operation"]
    try:
        if pricing["currency"] != "credits" or pricing["dynamic"]:
            raise ValueError("unknown pricing")
        if operation == "video.edit":
            entries = pricing["operations"][operation]["price_grid"]["entries"]
            tier = next(entry for entry in entries if entry["resolution"] == resolution)
            seconds = min(45, max(2, payload["video"].seconds.__ceil__()))
            total = Decimal(str(tier["fixed_price_usd"])) + seconds * _rate(tier["unit_price_usd"])
        else:
            tier = pricing["qualities"][resolution]
            seconds = max(payload["duration"], tier["minimum_seconds"])
            credits = max(seconds * _rate(tier["credits_per_second"]), _rate(tier["minimum_credits"]))
            if videos := payload.get("reference_videos"):
                addon = next(row for row in pricing["add_ons"] if row["id"] == "reference_video")
                credits += sum(v.seconds.__ceil__() for v in videos) * _rate(
                    addon["by_quality"][resolution]["credits_per_second"]
                )
            total = credits * CENT
        return _rate(total).quantize(CENT, rounding=ROUND_CEILING)
    except (KeyError, TypeError, ValueError, StopIteration, DecimalException) as exc:
        raise ProviderError(f"Protoface has no usable {resolution} price for this request", retryable=False) from exc


class ProtofaceClient:
    def __init__(self, key: str, http: httpx.Client, timeout_s: float = 600.0) -> None:
        self._key = key
        self.http = http
        self.timeout_s = timeout_s

    def _json(self, method: str, endpoint: str, *, key: str | None = None, body=None, timeout: float = 30) -> dict:
        headers = {"Authorization": f"Bearer {self._key}"}
        if key is not None:
            headers.update({"Idempotency-Key": key, "Content-Type": "application/json"})
        try:
            response = self.http.request(
                method, f"{API}/{endpoint}", headers=headers, content=body, timeout=timeout, follow_redirects=False
            )
        except httpx.RequestError as exc:
            raise ProviderError("Protoface connection failed", retryable=True) from exc
        if not response.is_success:
            code = response.status_code
            raise ProviderError(f"Protoface HTTP {code}", retryable=code >= 500 or code in (408, 429))
        try:
            data = response.json()
        except ValueError as exc:
            raise ProviderError("Protoface returned invalid JSON", retryable=True) from exc
        if not isinstance(data, dict):
            raise ProviderError("Protoface returned an invalid response", retryable=True)
        return data

    def _result(self, run_id: str) -> dict:
        endpoint = f"runs/{run_id}"
        deadline = time.monotonic() + self.timeout_s
        while (remaining := deadline - time.monotonic()) > 0:
            status = self._json("GET", f"{endpoint}/status", timeout=min(30, remaining)).get("status")
            if status in ("completed", "failed", "canceled"):
                return self._json("GET", endpoint)
            if status not in ("queued", "running"):
                raise ProviderError(f"Unexpected Protoface status for {run_id}", retryable=True)
            time.sleep(min(1.0, max(0, deadline - time.monotonic())))
        raise ProviderError(f"Timed out waiting for Protoface run {run_id}", retryable=True)

    def generate(self, payload: dict, budget: CostBudget, key: str, dest: Path) -> dict:
        catalog = self._json("GET", f"models/{MODEL}")
        if catalog.get("id") != MODEL or catalog.get("available") is not True:
            raise ProviderError("HappyWan is unavailable on Protoface", retryable=False)
        estimate = estimate_usd(catalog.get("pricing") or {}, payload)
        reservation = budget.reserve(
            float(estimate), payload["operation"], idempotency_key=key, provider="protoface", model=MODEL
        )
        run_id = reservation.provider_request_id
        if not run_id:
            if reservation.reused:
                # Protoface expires idempotency keys after 24h. An unresolved dispatch must not incur another charge.
                raise ProviderError("Previous Protoface submission needs reconciliation", retryable=False)
            with TemporaryFile(dir=dest.parent) as body:
                try:
                    for chunk in _json_parts(payload):
                        body.write(chunk)
                    body.seek(0)
                except (OSError, ValueError) as exc:
                    budget.release(reservation, "Could not prepare input media")
                    raise ProviderError("Could not prepare HappyWan input media", retryable=False) from exc
                try:
                    submitted = self._json("POST", f"run/{MODEL}", key=key, body=body, timeout=self.timeout_s)
                except ProviderError as exc:
                    if exc.retryable:
                        budget.mark_uncertain(reservation, str(exc))
                    else:
                        budget.release(reservation, str(exc))
                    raise
            run_id = submitted.get("id")
            if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
                budget.mark_uncertain(reservation, "Missing Protoface run ID")
                raise ProviderError("Protoface omitted its run ID", retryable=False)
            reservation = budget.record_request(reservation, run_id)

        if not RUN_ID.fullmatch(run_id):
            raise ProviderError("Invalid stored Protoface run ID", retryable=False)
        result = self._result(run_id)
        status = result.get("status")
        if result.get("id") != run_id or status not in ("completed", "failed", "canceled"):
            raise ProviderError(f"Invalid result for Protoface run {run_id}", retryable=True)
        credits = result.get("credits")
        charged = credits.get("charged") if isinstance(credits, dict) else None
        if type(charged) is int and charged >= 0:
            actual_usd = float(charged * CENT)
            budget.settle(reservation, actual_usd, provider_request_id=run_id)
        elif status == "failed":
            actual_usd = 0.0
            budget.release(reservation, "Protoface run failed")
        else:
            actual_usd = None
            budget.mark_uncertain(reservation, "Protoface omitted the final charge")
        if status != "completed":
            raise ProviderError(f"Protoface run {run_id} {status}", retryable=False)
        video = result.get("video")
        if not video:
            video = next(
                (
                    entry.get("file")
                    for entry in result.get("outputs") or []
                    if isinstance(entry, dict) and entry.get("modality") == "video"
                ),
                None,
            )
        if not isinstance(video, dict) or not isinstance(video.get("url"), str):
            raise ProviderError(f"Protoface run {run_id} has no video URL", retryable=True)

        # Signed output URLs can use a different host. The guarded download sends no API credentials.
        download_public_https_to_file(
            video["url"],
            dest,
            max_bytes=500 * 1024 * 1024,
            client=self.http,
            label="HappyWan video",
            redact=lambda _: "output transfer failed",
            validator=video_seconds,
        )
        return {
            "provider": "protoface",
            "model": MODEL,
            "run_id": run_id,
            "operation": payload["operation"],
            "estimated_usd": float(estimate),
            "charged_usd": actual_usd,
            "ai_generated": True,
        }


def video_seconds(path: Path) -> Decimal:
    from video_studio import ingest

    try:
        if ingest.sniff(path) != "isobmff":
            raise ValueError
        info = ingest.ffprobe(path, demuxer="mov")
        if not any(
            s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")
            for s in info["streams"]
        ):
            raise ValueError
        return _rate(info["format"]["duration"])
    except (KeyError, ValueError, TypeError, DecimalException) as exc:
        raise ProviderError("Expected a playable MP4 or MOV video", retryable=False) from exc
