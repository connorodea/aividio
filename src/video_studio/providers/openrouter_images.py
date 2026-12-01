"""Metered 1K stills through OpenRouter's dedicated Images API."""

import base64
import hashlib
import io
import json
import os
import re
import tempfile
import time
import uuid
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

import httpx
from PIL import Image

from video_studio.production.checkpoint import dump, lock_run, now
from video_studio.providers.base import MediaResult, ProviderError
from video_studio.timeline import VERTICAL_CANVAS, Canvas, Provenance

DEFAULT_MODEL = "black-forest-labs/flux-3-image-klein"
URL = "https://openrouter.ai/api/v1/images"
JOURNAL = "openrouter-image-receipts.json"
MAX_BYTES = 16 * 1024 * 1024
MAX_PIXELS = 25_000_000
RATIOS = ("1:1", "16:9", "9:16", "3:2", "2:3", "4:3", "3:4", "21:9", "9:21", "2:1", "1:2", "7:5", "5:7", "5:4", "4:5")


def _error(message: str) -> ProviderError:
    return ProviderError(message, retryable=False)


def _money(value) -> Decimal:
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("Invalid OpenRouter image price") from None
    if not result.is_finite() or result < 0:
        raise ValueError("Invalid OpenRouter image price")
    return result


def aspect_ratio(canvas: Canvas) -> str:
    w, h = canvas
    if w <= 0 or h <= 0:
        raise ValueError("Image canvas dimensions must be positive")
    return min(RATIOS, key=lambda ratio: abs(w / h - _ratio_value(ratio)))


def _ratio_value(ratio: str) -> float:
    a, b = ratio.split(":")
    return int(a) / int(b)


@dataclass(frozen=True)
class ImageReceipt:
    path: Path
    dispatch_id: str
    generation_id: str | None
    cost_usd: Decimal
    usage: dict
    cached: bool


@contextmanager
def _journal(directory: Path):
    # Hold the lock only for journal transactions. Other shots can generate in parallel.
    path = directory / JOURNAL
    with (directory / ".openrouter-images.lock").open("a+b") as handle:
        deadline = time.monotonic() + 30
        while True:
            try:
                lock_run(handle)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise _error("Timed out locking the OpenRouter image ledger") from None
                time.sleep(0.02)
        if not path.exists() and any(directory.glob("orimage-*.png")):
            raise _error("OpenRouter image ledger missing; restore the ledger before generating")
        rows = json.loads(path.read_bytes())["shots"] if path.exists() else {}
        yield rows
        dump(path, {"version": 1, "shots": rows})


def _total(rows: dict) -> Decimal:
    return sum((_money(r.get("cost_usd", r["reserved_usd"])) for r in rows.values()), Decimal(0))


def _image(data: bytes) -> tuple[str, tuple[int, int]]:
    with Image.open(io.BytesIO(data)) as image:
        if image.format not in {"PNG", "JPEG", "WEBP"} or image.width * image.height > MAX_PIXELS:
            raise ValueError("Unsupported or oversized image")
        image.load()
        return Image.MIME[image.format], image.size


def _references(paths: Sequence[Path]) -> list[dict]:
    if len(paths) > 10:
        raise ValueError("FLUX accepts at most ten reference images")
    refs = []
    total_size = 0
    for path in paths:
        with Path(path).open("rb") as handle:
            data = handle.read(MAX_BYTES - total_size + 1)
        total_size += len(data)
        if total_size > MAX_BYTES:
            raise ValueError("Reference images exceed 16 MiB")
        mime, _ = _image(data)
        encoded = base64.b64encode(data).decode("ascii")
        refs.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}})
    return refs


class OpenRouterImageProvider:
    """One instance per job. A stable work directory and shot ID make paid retries safe."""

    name = "openrouter_image"
    max_batch = 1
    license = "AI-generated via OpenRouter"

    def __init__(
        self,
        api_key: str,
        *,
        max_job_usd,
        model: str = DEFAULT_MODEL,
        max_image_usd="0.009",
        client: httpx.Client | None = None,
    ):
        if not api_key:
            raise _error("VS_OPENROUTER_API_KEY is not set")
        if not re.fullmatch(r"[a-zA-Z0-9_-]+/[a-zA-Z0-9_.-]+", model):
            raise ValueError("Invalid OpenRouter image model")
        self.model = model
        self._key = api_key
        self._cap = _money(max_job_usd)
        self._unit = _money(max_image_usd)
        self._http = client or httpx
        self._price_checked = 0.0

    @staticmethod
    def recorded_cost(work_dir: Path, *, job_id: str | None = None) -> Decimal:
        """Actual charges for this job, including charged attempts that yielded no usable image."""
        path = Path(work_dir) / JOURNAL
        if not path.is_file():
            raise _error("Cannot verify image costs without the job image ledger")
        rows = [
            row
            for row in json.loads(path.read_bytes())["shots"].values()
            if job_id is None or row.get("billing_job") == job_id
        ]
        if any("cost_usd" not in row for row in rows):
            raise _error("OpenRouter image charges require reconciliation")
        return sum((_money(row["cost_usd"]) for row in rows), Decimal(0))

    @staticmethod
    def shot_cost(directory: Path, shot_id: str) -> Decimal | None:
        path = directory / JOURNAL
        if not path.exists():
            return None
        row = json.loads(path.read_bytes())["shots"].get(shot_id, {})
        return _money(row["cost_usd"]) if "cost_usd" in row else None

    def available(self) -> bool:
        return True

    def _check_price(self):
        # Only fixed per-output tiers can be bounded before dispatch, including reference edits.
        if self._price_checked and time.monotonic() - self._price_checked < 60:
            return
        try:
            response = self._http.get(f"{URL}/models/{self.model}/endpoints", timeout=10)
            response.raise_for_status()
            catalog = response.json()
            endpoints = catalog["endpoints"]
            if catalog["id"] != self.model or not endpoints:
                raise ValueError
            for endpoint in endpoints:
                prices = endpoint["pricing"]
                if any(row["billable"] != "output_image" or row["unit"] != "image" for row in prices):
                    raise ValueError
                tier = [r for r in prices if str(r.get("variant", "")).lower() in ("", "1k")]
                if not tier or any(_money(r["cost_usd"]) > self._unit for r in tier):
                    raise ValueError
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            raise _error("OpenRouter has no verified 1K price within the per-image limit") from None
        self._price_checked = time.monotonic()

    def _post(self, payload: dict, record: dict) -> dict:
        headers = {"Authorization": f"Bearer {self._key}", "X-Title": "Video Studio"}
        with self._http.stream(
            "POST", URL, headers=headers, json=payload, timeout=httpx.Timeout(150, connect=10)
        ) as response:
            record["http_status"] = response.status_code
            record["request_id"] = response.headers.get("x-request-id") or response.headers.get(
                "x-openrouter-request-id"
            )
            record["generation_id"] = response.headers.get("x-generation-id") or response.headers.get(
                "x-openrouter-generation-id"
            )
            response.raise_for_status()
            raw = bytearray()
            for chunk in response.iter_bytes(64 * 1024):
                raw.extend(chunk)
                if len(raw) > 24 * 1024 * 1024:
                    raise ValueError("Image response too large")
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise ValueError("Invalid OpenRouter image response")
            record["request_id"] = body.get("request_id") or record["request_id"]
            record["generation_id"] = body.get("generation_id") or body.get("id") or record["generation_id"]
            usage = body["usage"]
            record["cost_usd"] = str(_money(usage["cost"]))
            record["usage"] = usage
            return body

    def draw(
        self,
        prompt: str,
        *,
        shot_id: str,
        work_dir: Path,
        canvas: Canvas = VERTICAL_CANVAS,
        seed: int | None = None,
        references: Sequence[Path] = (),
        billing_job: str | None = None,
        job_image_limit_usd=None,
    ) -> ImageReceipt:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,119}", shot_id):
            raise ValueError("Invalid image shot ID")
        if not prompt.strip() or seed is not None and (type(seed) is not int or not 0 <= seed <= 2**32 - 1):
            raise ValueError("Enter an image prompt and a valid unsigned 32-bit seed")
        ratio = aspect_ratio(canvas)
        payload = {
            "model": self.model,
            "prompt": prompt,
            "aspect_ratio": ratio,
            "resolution": "1K",
            "output_format": "png",
            "response_format": "b64_json",
            "n": 1,
        }
        if seed is not None:
            payload["seed"] = seed
        if references:
            payload["input_references"] = _references(references)
        fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        directory = Path(work_dir)
        directory.mkdir(parents=True, exist_ok=True)
        dest = directory / f"orimage-{shot_id}.png"
        with _journal(directory) as rows:
            if row := rows.get(shot_id):
                if row["fingerprint"] != fingerprint:
                    raise _error(
                        f"{shot_id}: image request changed; use a new shot ID for an intentional new generation"
                    )
                if row["status"] != "complete":
                    raise _error(
                        f"{shot_id}: prior {row['status']} dispatch; reconcile the image ledger before retrying"
                    )
                if _money(row["cost_usd"]) > _money(row["reserved_usd"]):
                    raise _error(f"{shot_id}: billed above the quoted price; reconcile the image ledger")
                if not dest.is_file() or hashlib.sha256(dest.read_bytes()).hexdigest() != row["sha256"]:
                    raise _error(f"{shot_id}: cached image missing or changed; restore the recorded image")
                return ImageReceipt(
                    dest, row["dispatch_id"], row["generation_id"], _money(row["cost_usd"]), row["usage"], True
                )
            if any(row["status"] == "uncertain" for row in rows.values()):
                raise _error("Reconcile the unknown OpenRouter image charge before sending another request")
            if any(
                "cost_usd" in row and _money(row["cost_usd"]) > _money(row["reserved_usd"]) for row in rows.values()
            ):
                raise _error("OpenRouter billed more than its quoted image price; reconcile charges before continuing")
            cap = self._cap if job_image_limit_usd is None else min(self._cap, _money(job_image_limit_usd))
            if _total(rows) + self._unit > cap:
                raise _error("OpenRouter image job budget exhausted")
            self._check_price()
            record = {
                "billing_job": billing_job,
                "dispatch_id": uuid.uuid4().hex,
                "fingerprint": fingerprint,
                "model": self.model,
                "aspect_ratio": ratio,
                "reserved_usd": str(self._unit),
                "status": "pending",
                "started_at": now(),
            }
            rows[shot_id] = record
        # The pending reservation is durable before any paid bytes leave this process.
        try:
            body = self._post(payload, record)
            with _journal(directory) as rows:
                rows[shot_id].update(record)
            if _money(record["cost_usd"]) > self._unit:
                record["status"] = "overcharged"
                raise _error(f"{shot_id}: billed above the quoted price; reconcile the image ledger")
            if not isinstance(body["data"], list) or len(body["data"]) != 1:
                raise ValueError("Expected exactly one generated image")
            data = base64.b64decode(body["data"][0]["b64_json"], validate=True)
            if len(data) > MAX_BYTES:
                raise ValueError("Image exceeds 16 MiB")
            mime, (w, h) = _image(data)
            if mime != "image/png" or max(w, h) < 768 or abs((w / h) / _ratio_value(ratio) - 1) > 0.04:
                raise ValueError("Image format, resolution or aspect ratio differs from the request")
            with tempfile.NamedTemporaryFile(dir=directory, delete=False) as temp:
                tmp = Path(temp.name)
                try:
                    temp.write(data)
                    temp.flush()
                    os.fsync(temp.fileno())
                except BaseException:
                    tmp.unlink(missing_ok=True)
                    raise
            try:
                os.replace(tmp, dest)
            finally:
                tmp.unlink(missing_ok=True)
            record.update(status="complete", sha256=hashlib.sha256(data).hexdigest(), width=w, height=h)
        except (httpx.HTTPError, OSError, ValueError, TypeError, IndexError, KeyError) as exc:
            record["status"] = "failed" if "cost_usd" in record else "uncertain"
            raise _error(
                f"{shot_id}: image dispatch {record['status']} ({type(exc).__name__}); inspect the image ledger"
            ) from None
        finally:
            record["updated_at"] = now()
            with _journal(directory) as rows:
                rows[shot_id].update(record)
        return ImageReceipt(
            dest, record["dispatch_id"], record["generation_id"], _money(record["cost_usd"]), record["usage"], False
        )

    def fetch(self, query: str, index: int, out_dir: Path, width: int, height: int) -> MediaResult:
        receipt = self.draw(
            query,
            shot_id=f"scene-{index:04d}",
            work_dir=out_dir,
            canvas=(width, height),
            billing_job=out_dir.parent.name,
        )
        return MediaResult(receipt.path, "image", Provenance(source=self.name, license=self.license, engine=self.model))

    def generate(
        self,
        prompt: str,
        n: int,
        dest_dir: Path,
        tag: str,
        *,
        canvas: Canvas = VERTICAL_CANVAS,
        job_image_limit_usd=None,
    ):
        from video_studio.director.media import save_thumb
        from video_studio.director.models import Candidate

        if n != 1:
            raise ValueError("OpenRouter requests generate one candidate at a time")
        shot = self.draw(
            prompt,
            shot_id=tag,
            work_dir=dest_dir,
            canvas=canvas,
            billing_job=dest_dir.parent.parent.name,
            job_image_limit_usd=job_image_limit_usd,
        )
        thumb = save_thumb(shot.path.read_bytes(), dest_dir / "thumbs" / f"orimage-{tag}.jpg", canvas)
        with Image.open(shot.path) as image:
            w, h = image.size
        candidate = Candidate(
            id=f"orimage-{tag}",
            source=self.name,
            kind="image",
            path=str(shot.path),
            thumb=str(thumb),
            width=w,
            height=h,
            license=self.license,
        )
        return [candidate], float(shot.cost_usd)
