"""Asset generation and vision QA.

assets: N candidates per shot (Pexels stock video/photo search, Replicate or fal.ai images for `ai_image` shots), each
with a small local thumbnail. Stock results are filtered on the shot's subject using Pexels' own descriptions (photo alt
text, video page slug) before anything is downloaded: stock search is fuzzy, and "octopus opening jar" otherwise
returns jars, jellyfish and turtles.

vision: a vision model scores every shot's candidates against the shot's intent and the style bible (relevance,
quality/artifacts/anatomy, text in image, style). The best passing candidate is kept; otherwise the shot is
regenerated with the judge's better query/prompt (max 2 times). Shots are judged in parallel, then assigned in
order so the same clip is not used twice in a row. A shot with no passing candidate is dropped when its beat has
another shot; a beat with none borrows the nearest passing shot (at most a third of the beats), else the stage
fails.
"""

import hashlib
import io
import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
from PIL import Image

from video_studio.director import generated_images, prompts
from video_studio.director.context import Ctx, checked
from video_studio.director.generated_images import owns_candidate, stage_image
from video_studio.director.llm import CapReached
from video_studio.director.models import (
    AssetSet,
    Candidate,
    CandidatePool,
    CandidateScore,
    GateResult,
    Shot,
    ShotChoice,
    ShotList,
    VisionVerdict,
)
from video_studio.illustrate.provider import DOODLE_SOURCE
from video_studio.providers import netguard
from video_studio.providers.base import ProviderError
from video_studio.timeline import VERTICAL_CANVAS, Canvas

log = logging.getLogger(__name__)

THUMB_WIDTH = 320
MAX_THUMB_BYTES = 8 * 1024 * 1024
MAX_FILE_BYTES = 200 * 1024 * 1024
PASS_RELEVANCE, PASS_QUALITY = 6.0, 5.0
# 4-5 on the vision rubric: the subject is clearly visible, the intended action or detail is not.
FALLBACK_RELEVANCE = 4.0
WORKERS = 4
PER_PAGE = 20
SUBJECT_PAGE = 80  # Pexels' maximum: one wide search per subject serves every shot about it
MIN_INTERVAL_S = 1.2
THROTTLE_PAUSE_S = 120.0


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def save_thumb(data: bytes, dest: Path, canvas: Canvas = VERTICAL_CANVAS) -> Path:
    """Downscale an image to THUMB_WIDTH and save it as JPEG (what the vision model sees)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(io.BytesIO(data)) as img:
        img = img.convert("RGB")
        w, h = img.size
        width, height = canvas
        if w * height > h * width:
            cw = max(1, h * width // height)
            img = img.crop(((w - cw) // 2, 0, (w - cw) // 2 + cw, h))
        elif width >= height and w * height < h * width:
            ch = max(1, w * height // width)
            img = img.crop((0, (h - ch) // 2, w, (h - ch) // 2 + ch))
        img.thumbnail((THUMB_WIDTH, THUMB_WIDTH * 2))
        img.save(dest, format="JPEG", quality=82)
    return dest


def _get(client: httpx.Client, url: str, max_bytes: int, tries: int = 2) -> bytes:
    for attempt in range(tries):
        try:
            return _get_once(client, url, max_bytes)
        except ProviderError as exc:
            if not exc.retryable or attempt == tries - 1:
                raise
            time.sleep(1.0)
    raise AssertionError("unreachable")


def _thumb(client: httpx.Client, url: str, dest: Path, canvas: Canvas) -> Path | None:
    """A candidate whose preview cannot be fetched is skipped, not fatal."""
    try:
        return save_thumb(_get(client, url, MAX_THUMB_BYTES), dest, canvas)
    except (ProviderError, OSError) as exc:
        log.warning("director: skipping candidate, preview %s failed: %s", dest.stem, str(exc)[:160])
        return None


def _get_once(client: httpx.Client, url: str, max_bytes: int) -> bytes:
    netguard.require_public_https(url)
    try:
        with client.stream("GET", url, follow_redirects=True) as r:
            if r.status_code >= 400:
                raise ProviderError(
                    f"download of {url} failed with HTTP {r.status_code}", retryable=r.status_code >= 500
                )
            buf = bytearray()
            for chunk in r.iter_bytes():
                buf += chunk
                if len(buf) > max_bytes:
                    raise ProviderError(f"download of {url} exceeds {max_bytes} bytes", retryable=False)
            return bytes(buf)
    except httpx.HTTPError as exc:
        raise ProviderError(f"download of {url} failed: {exc}", retryable=True) from exc


def _portrait(item: dict) -> bool:
    return (item.get("height") or 0) >= (item.get("width") or 0)


def excluded(text: str, words: list[str]) -> bool:
    return any(mentions(text, w) for w in words if w.strip())


_STOP = frozenset(
    "the and for its are was his her our you not but has had can all any how why who out off one two "
    "with from that this into over under their about while they them what when where which".split()
)


def overlap(text: str, wanted: str) -> int:
    """How many distinct content words of `wanted` (3+ letters, by 5-letter stem) appear in `text`."""
    have = {w[:5] for w in re.findall(r"[a-z]+", text.lower())}
    return len({w[:5] for w in re.findall(r"[a-z]+", wanted.lower()) if len(w) >= 3 and w not in _STOP} & have)


def mentions(text: str, subject: str) -> bool:
    """True when every word of `subject` (3+ letters) appears in `text`, by 5-letter stem (octopus ~ octopuses)."""
    words = re.findall(r"[a-z]+", text.lower())
    stems = [w[:5] for w in re.findall(r"[a-z]+", subject.lower()) if len(w) >= 3]
    return bool(stems) and all(any(w.startswith(s) for w in words) for s in stems)


# --- sources ---------------------------------------------------------------------------------------------------


class PexelsStock:
    """Pexels video and photo search (Pexels License: free for commercial use, no attribution required)."""

    name = "pexels"
    VIDEOS = "https://api.pexels.com/videos/search"
    PHOTOS = "https://api.pexels.com/v1/search"

    def __init__(
        self,
        api_key: str,
        client: httpx.Client | None = None,
        cache_dir: Path | None = None,
        cache_ttl_s: int = 7 * 86400,
        sleep=time.sleep,
    ) -> None:
        self._key = api_key
        self._client = client or httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0))
        self._cache, self._ttl, self._sleep = cache_dir, cache_ttl_s, sleep
        self._lock, self._pace_lock, self._last = threading.Lock(), threading.Lock(), 0.0
        self._pages: dict[str, dict] = {}  # this process's copy of every page fetched
        self._blocked_until = 0.0
        self._key_locks: dict[str, threading.Lock] = {}

    def _pace(self) -> None:
        """Pexels throttles bursts ("Throttle limit exceeded"): searches from all shot workers go out one at a time,
        at most one per MIN_INTERVAL_S."""
        with self._pace_lock:
            wait = self._last + MIN_INTERVAL_S - time.monotonic()
            if wait > 0:
                self._sleep(wait)
            self._last = time.monotonic()

    def _search(self, url: str, query: str, page: int, per_page: int = PER_PAGE) -> dict[str, Any]:
        """One search page, from memory or the disk cache when fresh; concurrent identical searches wait for one
        request. HTTP 429 backs off and retries."""
        # All orientations: portrait-only stock is a small fraction of Pexels (almost no live octopus footage).
        params = {"query": query, "per_page": per_page, "page": page}
        key = hashlib.sha256(json.dumps([url, params], sort_keys=True).encode()).hexdigest()
        with self._lock:
            key_lock = self._key_locks.setdefault(key, threading.Lock())
        with key_lock:
            if key not in self._pages:
                self._pages[key] = self._fetch_page(url, params, key)
            return self._pages[key]

    def _fetch_page(self, url: str, params: dict, key: str) -> dict[str, Any]:
        cached = self._cache / f"{key}.json" if self._cache else None
        if cached and cached.exists() and time.time() - cached.stat().st_mtime < self._ttl:
            return json.loads(cached.read_text())
        if time.monotonic() < self._blocked_until:
            raise ProviderError("pexels search throttled (HTTP 429); waiting before searching again", retryable=True)
        for attempt in range(2):
            self._pace()
            try:
                r = self._client.get(url, params=params, headers={"Authorization": self._key})
            except httpx.HTTPError as exc:
                raise ProviderError(f"pexels search failed: {exc}", retryable=True) from exc
            if r.status_code != 429:
                break
            if attempt == 0:
                self._sleep(3.0)
        if r.status_code == 429:
            # Every request while throttled extends the throttle: stop searching for a while, from every thread.
            self._blocked_until = time.monotonic() + THROTTLE_PAUSE_S
        if r.status_code >= 300:
            raise ProviderError(
                f"pexels search failed with HTTP {r.status_code}", retryable=r.status_code in (429, 500, 502, 503)
            )
        body = r.json()
        if cached:
            cached.parent.mkdir(parents=True, exist_ok=True)
            tmp = cached.with_suffix(".tmp")
            tmp.write_text(json.dumps(body))
            tmp.replace(cached)
        return body

    @staticmethod
    def _video_file(video: dict, canvas: Canvas = VERTICAL_CANVAS) -> dict | None:
        """The smallest file whose centre crop reaches five sixths of the canvas height, else the sharpest."""
        files = [f for f in video.get("video_files") or [] if f.get("file_type") == "video/mp4" and f.get("link")]
        width, height = canvas

        def crop_height(f: dict) -> float:
            return min(f.get("height") or 0, (f.get("width") or 0) * height / width)

        sharp = [f for f in files if crop_height(f) >= height * 5 / 6]
        if sharp:
            return min(sharp, key=crop_height)
        return max(files, key=crop_height, default=None)

    @staticmethod
    def _slug(url: str) -> str:
        m = re.search(r"/video/([^/]+?)-?\d*/?$", url or "")
        return (m.group(1) if m else "").replace("-", " ")

    def _rows(self, query: str, kind: str, page: int, per_page: int) -> list[tuple[str, dict]]:
        if kind == "video":
            items = self._search(self.VIDEOS, query, page, per_page).get("videos") or []
            return [(self._slug(v.get("url", "")), v) for v in items]
        items = self._search(self.PHOTOS, query, page, per_page).get("photos") or []
        return [(p.get("alt") or "", p) for p in items]

    def search(
        self,
        query: str,
        kind: str,
        n: int,
        page: int,
        thumbs: Path,
        exclude: set[str],
        subject: str = "",
        avoid: list[str] | None = None,
        rank: str = "",
        per_page: int = PER_PAGE,
        *,
        canvas: Canvas = VERTICAL_CANVAS,
    ) -> list[Candidate]:
        """Up to n candidates; with `subject`, only results whose description mentions it and none of `avoid`;
        with `rank`, the results whose description shares most words with it come first."""
        rows = self._rows(query, kind, page, per_page)
        if subject:
            rows = [r for r in rows if mentions(r[0], subject) and not excluded(r[0], avoid or [])]
        if rank:
            portrait = canvas[1] >= canvas[0]
            rows = sorted(rows, key=lambda r: (-overlap(r[0], rank), _portrait(r[1]) != portrait))
        out: list[Candidate] = []
        for text, item in rows:
            cand = self._candidate(kind, item, text, thumbs, exclude, canvas)
            if cand is not None:
                out.append(cand)
            if len(out) >= n:
                break
        return out

    def _candidate(
        self, kind: str, item: dict, text: str, thumbs: Path, exclude: set[str], canvas: Canvas
    ) -> Candidate | None:
        if kind == "video":
            cid = f"pexels-v{item['id']}"
            f = self._video_file(item, canvas)
            if cid in exclude or f is None or not item.get("image") or (item.get("duration") or 0) < 2:
                return None
            thumb = _thumb(self._client, item["image"], thumbs / f"{cid}.jpg", canvas)
            if thumb is None:
                return None
            return Candidate(
                id=cid,
                source="pexels_video",
                kind="video",
                thumb=str(thumb),
                url=f["link"],
                duration_s=float(item.get("duration") or 0),
                width=f.get("width"),
                height=f.get("height"),
                author=(item.get("user") or {}).get("name"),
                page=item.get("url"),
                license="Pexels License",
            )
        cid = f"pexels-p{item['id']}"
        src = item.get("src") or {}
        if cid in exclude or not src.get("original"):
            return None
        width, height = canvas
        orientation = "portrait" if height >= width else "landscape"
        thumb = _thumb(self._client, src.get(orientation) or src["original"], thumbs / f"{cid}.jpg", canvas)
        if thumb is None:
            return None
        return Candidate(
            id=cid,
            source="pexels_photo",
            kind="image",
            thumb=str(thumb),
            url=src["original"] + f"?auto=compress&cs=tinysrgb&fit=crop&h={height}&w={width}",
            width=item.get("width"),
            height=item.get("height"),
            author=item.get("photographer"),
            page=item.get("url"),
            license="Pexels License",
        )

    def fetch(self, candidate: Candidate, dest_dir: Path) -> Path:
        ext = "mp4" if candidate.kind == "video" else "jpg"
        dest = dest_dir / f"{candidate.id}.{ext}"
        with self._lock:
            file_lock = self._key_locks.setdefault(f"file:{dest}", threading.Lock())
        with file_lock:  # two shots may share a clip (a borrowed beat): download it once
            if not dest.exists():
                dest_dir.mkdir(parents=True, exist_ok=True)
                data = _get(self._client, candidate.url or "", MAX_FILE_BYTES)
                tmp = dest.with_suffix(".part")
                tmp.write_bytes(data)
                tmp.replace(dest)
        return dest


class FalImages:
    """fal.ai text-to-image (FLUX schnell by default, Apache-2.0 outputs), several images per request."""

    name = "fal"
    max_batch = 6

    def __init__(
        self,
        client,
        model: str = "fal-ai/flux/schnell",
        price_per_megapixel: float = 0.003,
        status_file: Path | None = None,
        *,
        style: Any | None = None,
        quality_tier: str | None = None,
    ) -> None:
        self._client, self._model, self._price, self._status = client, model, price_per_megapixel, status_file
        self._style = style
        self._quality_tier = quality_tier

    def available(self) -> bool:
        """False for an hour after fal refused a request outright (exhausted balance, locked or bad key), so shot
        lists stop asking for AI images that would only fall back to stock."""
        if self._status is None or not self._status.exists():
            return True
        try:
            return time.time() > json.loads(self._status.read_text()).get("unavailable_until", 0)
        except (OSError, ValueError):
            return True

    def generate(
        self, prompt: str, n: int, dest_dir: Path, tag: str, *, canvas: Canvas = VERTICAL_CANVAS
    ) -> tuple[list[Candidate], float]:
        try:
            return self._generate(prompt, n, dest_dir, tag, canvas)
        except ProviderError as exc:
            if not exc.retryable and self._status is not None:
                self._status.parent.mkdir(parents=True, exist_ok=True)
                self._status.write_text(json.dumps({"unavailable_until": time.time() + 3600, "reason": str(exc)[:300]}))
            raise

    def _generate(self, prompt: str, n: int, dest_dir: Path, tag: str, canvas: Canvas) -> tuple[list[Candidate], float]:
        from video_studio.providers.fal import IMAGE_EXTENSIONS, MAX_IMAGE_BYTES, _fit_size
        from video_studio.visual_styles import build_fal_image_prompt, model_license

        w, h = _fit_size(*canvas)
        cost = round(self._price * w * h / 1_000_000 * n, 6)
        effective_prompt = build_fal_image_prompt(prompt, self._style) if self._style is not None else prompt
        result = self._client.run(
            self._model,
            {
                "prompt": effective_prompt,
                "image_size": {"width": w, "height": h},
                "num_images": n,
                "enable_safety_checker": True,
            },
        )
        style_id = getattr(self._style, "id", None) if self._style is not None else None
        out = []
        for i, img in enumerate((result or {}).get("images") or []):
            url = img.get("url") if isinstance(img, dict) else None
            if not isinstance(url, str):
                continue
            ext = IMAGE_EXTENSIONS.get(img.get("content_type"), "png")
            dest = dest_dir / f"fal-{tag}-{i}.{ext}"
            self._client.download(url, dest, MAX_IMAGE_BYTES)
            thumb = save_thumb(dest.read_bytes(), dest_dir / "thumbs" / f"fal-{tag}-{i}.jpg", canvas)
            out.append(
                Candidate(
                    id=f"fal-{tag}-{i}",
                    source=f"fal:{self._model}" if self._quality_tier else "fal",
                    kind="image",
                    thumb=str(thumb),
                    path=str(dest),
                    width=w,
                    height=h,
                    license=model_license(self._model, "image"),
                    model=self._model,
                    visual_style=style_id,
                    quality_tier=self._quality_tier or "standard",
                )
            )
        return out, cost


class ReplicateImages:
    """Replicate text-to-image (FLUX schnell by default, Apache-2.0 outputs), up to four images per prediction.
    Unavailable for an hour after Replicate refuses the account (insufficient credit, bad token)."""

    name = "replicate"
    max_batch = 4

    def __init__(self, client, model: str = "black-forest-labs/flux-schnell", price_per_image: float = 0.003) -> None:
        self._client, self._model, self._price = client, model, price_per_image

    def available(self) -> bool:
        return self._client.available()

    def generate(
        self, prompt: str, n: int, dest_dir: Path, tag: str, *, canvas: Canvas = VERTICAL_CANVAS
    ) -> tuple[list[Candidate], float]:
        from video_studio.providers.replicate import IMAGE_LICENSE, MAX_IMAGE_BYTES, image_inputs, output_urls

        n = max(1, min(n, self.max_batch))
        urls = output_urls(self._client.run(self._model, image_inputs(prompt, *canvas, n)))
        cost = round(self._price * n, 6)  # billed per generated image, including any the safety filter withheld
        out = []
        for i, url in enumerate(urls[:n]):
            ext = Path(url.split("?", 1)[0]).suffix.lstrip(".").lower() or "jpg"
            dest = dest_dir / f"replicate-{tag}-{i}.{ext}"
            self._client.download(url, dest, MAX_IMAGE_BYTES)
            thumb = save_thumb(dest.read_bytes(), dest_dir / "thumbs" / f"replicate-{tag}-{i}.jpg", canvas)
            with Image.open(dest) as im:
                w, h = im.size
            out.append(
                Candidate(
                    id=f"replicate-{tag}-{i}",
                    source=self.name,
                    kind="image",
                    thumb=str(thumb),
                    path=str(dest),
                    width=w,
                    height=h,
                    license=IMAGE_LICENSE,
                )
            )
        return out, cost


class OpenAIImages:
    """Direct OpenAI image generator adapter for the director pipeline."""

    name = "dalle"
    max_batch = 1

    def __init__(self, api_key: str, *, model: str = "gpt-image-1", quality: str = "medium", client=None) -> None:
        from video_studio.providers.openai_images import OpenAIImageProvider

        self._provider = OpenAIImageProvider(api_key, model=model, quality=quality, client=client)

    def available(self) -> bool:
        try:
            return self._provider.verify_model_available()
        except ProviderError:
            return False

    def generate(
        self, prompt: str, n: int, dest_dir: Path, tag: str, *, canvas: Canvas = VERTICAL_CANVAS
    ) -> tuple[list[Candidate], float]:
        w, h = canvas
        dest = dest_dir / f"openai-{tag}-0.png"
        res = self._provider.generate(prompt, size=f"{w}x{h}", output_path=dest)
        thumb = save_thumb(dest.read_bytes(), dest_dir / "thumbs" / f"openai-{tag}-0.jpg", canvas)
        with Image.open(dest) as im:
            rw, rh = im.size
        est = self._provider.estimate_cost(f"{w}x{h}")
        cost = float(est.estimated_usd or 0.0)
        return [
            Candidate(
                id=f"openai-{tag}-0",
                source=self.name,
                kind="image",
                thumb=str(thumb),
                path=str(dest),
                width=rw,
                height=rh,
                license=res.provenance.license,
                model=self._provider.model,
            )
        ], cost


class OpenRouterImages:
    """Text-to-image through OpenRouter's chat API (Gemini image models), one image per request. The AI fallback
    when Replicate and fal.ai are unavailable; about $0.035 an image (2026-10-25), so a job asks for one image per AI
    shot."""

    name = "openrouter_image"
    URL = "https://openrouter.ai/api/v1/chat/completions"
    LICENSE = "AI-generated; Google Gemini image model via OpenRouter (outputs owned by the requester)"

    def __init__(self, api_key: str, model: str, client: httpx.Client | None = None) -> None:
        self._key, self._model = api_key, model
        self._client = client or httpx.Client(timeout=httpx.Timeout(120.0, connect=10.0))

    def available(self) -> bool:
        return True

    def generate(
        self, prompt: str, n: int, dest_dir: Path, tag: str, *, canvas: Canvas = VERTICAL_CANVAS
    ) -> tuple[list[Candidate], float]:
        import base64

        width, height = canvas
        aspect_ratio = "16:9" if width > height else "9:16" if width < height else "1:1"
        out, cost = [], 0.0
        for i in range(n):
            try:
                r = self._client.post(
                    self.URL,
                    headers={"Authorization": f"Bearer {self._key}", "X-Title": "Video Studio director"},
                    json={
                        "model": self._model,
                        "modalities": ["image", "text"],
                        "image_config": {"aspect_ratio": aspect_ratio},
                        "usage": {"include": True},
                        "messages": [{"role": "user", "content": prompt}],
                    },
                )
            except httpx.HTTPError as exc:
                raise ProviderError(f"OpenRouter image request failed: {exc}", retryable=True) from exc
            if r.status_code >= 400:
                raise ProviderError(
                    f"OpenRouter image request failed with HTTP {r.status_code}", retryable=r.status_code >= 500
                )
            body = r.json()
            cost += float((body.get("usage") or {}).get("cost") or 0.0)
            images = ((body.get("choices") or [{}])[0].get("message") or {}).get("images") or []
            url = images[0].get("image_url", {}).get("url", "") if images else ""
            if not url.startswith("data:image/"):
                continue
            dest = dest_dir / f"orimg-{tag}-{i}.png"
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(base64.b64decode(url.split(",", 1)[1]))
            thumb = save_thumb(dest.read_bytes(), dest_dir / "thumbs" / f"orimg-{tag}-{i}.jpg", canvas)
            with Image.open(dest) as im:
                w, h = im.size
            out.append(
                Candidate(
                    id=f"orimg-{tag}-{i}",
                    source=self.name,
                    kind="image",
                    thumb=str(thumb),
                    path=str(dest),
                    width=w,
                    height=h,
                    license=self.LICENSE,
                )
            )
        return out, round(cost, 6)


# --- assets stage ----------------------------------------------------------------------------------------------


def _rel(ctx: Ctx, path: str | Path) -> str:
    p = Path(path)
    return str(p.relative_to(ctx.job_dir)) if p.is_absolute() and p.is_relative_to(ctx.job_dir) else str(p)


def _abs(ctx: Ctx, path: str) -> Path:
    p = Path(path)
    return p if p.is_absolute() else ctx.job_dir / p


def _ai_prompt(shot: Shot, style, canvas: Canvas = VERTICAL_CANVAS, prompt: str = "") -> str:
    from video_studio.providers.openrouter_images import aspect_ratio

    base = prompt or shot.prompt or shot.intent
    return (
        f"{base}. Style: {style.look}; palette {style.palette}; {style.lighting}; {style.lens}. "
        f"Composition {aspect_ratio(canvas)}, no text, no watermark, no logos."
    )


def ai_sources(ctx: Ctx) -> list:
    """AI image sources that will take a request now, in order: the primary (Replicate, or fal when Replicate is not
    configured), the backup (fal when both are), then OpenRouter images."""
    deps = ctx.deps
    return [x for x in (deps.images, deps.images_backup, deps.images_fallback) if x is not None and x.available()]


def ai_available(ctx: Ctx) -> bool:
    return bool(ai_sources(ctx))


def _stock(ctx: Ctx, shot: Shot, query: str, page: int, exclude: set[str], n: int) -> list[Candidate]:
    """Subject-matched stock candidates ranked against the shot. First pass: one wide search per subject and kind,
    shared by every shot about that subject (free Pexels keys allow about 200 searches an hour), ranked by how much
    of the shot's query and intent each result's description mentions. Regeneration (page > 1): the judge's query
    first, then deeper into the subject's results."""
    assert ctx.deps.stock is not None
    thumbs = ctx.job_dir / "director" / "candidates" / "thumbs"
    kinds = ["video", "image"] if shot.source == "stock_video" else ["image", "video"]
    subject = shot.subject or query
    rank = f"{query} {shot.intent}"
    if page == 1:
        plan = [(subject, kinds[0], 1, SUBJECT_PAGE), (subject, kinds[1], 1, SUBJECT_PAGE)]
    else:
        plan = [(query, kinds[0], 1, PER_PAGE), (subject, kinds[0], page, SUBJECT_PAGE)]
    found: list[Candidate] = []
    for q, kind, pg, per in plan:
        found += ctx.deps.stock.search(
            q,
            kind,
            n - len(found),
            pg,
            thumbs,
            exclude | {c.id for c in found},
            shot.subject,
            shot.exclude,
            rank=rank,
            per_page=per,
            canvas=ctx.template.canvas,
        )
        if len(found) >= n:
            return found
    if not found and page == 1:  # nothing described with the subject: the vision judge decides among plain results
        found = ctx.deps.stock.search(query, kinds[0], n, 1, thumbs, exclude, canvas=ctx.template.canvas)
    return found


def candidates_for(
    ctx: Ctx, shot: Shot, style, query: str, prompt: str, page: int, exclude: set[str], notes: list[str]
) -> list[Candidate]:
    n = 1 if ctx.director.degraded else ctx.director.config.candidates
    work = ctx.job_dir / "director" / "candidates"
    canvas = ctx.template.canvas
    if generated_images.required(ctx):
        from video_studio.providers.openrouter_images import OpenRouterImageProvider

        source = ctx.deps.images
        if not isinstance(source, OpenRouterImageProvider):
            raise ProviderError("OpenRouter image generation unavailable", retryable=False)
        other_spend = sum(u.cost_usd for u in ctx.director.budget.usage if u.model != source.name)
        image_limit = max(0.0, round(ctx.director.config.max_usd - other_spend, 6))
        started = time.monotonic()
        tag = f"{shot.id}-p{page}"
        step = f"assets:{tag}"
        try:
            found, _ = source.generate(
                _ai_prompt(shot, style, canvas, prompt), 1, work, tag, canvas=canvas, job_image_limit_usd=image_limit
            )
        finally:
            # Count charged invalid images and completed calls recovered from an interrupted stage exactly once.
            cost = source.shot_cost(work, tag)
            if cost is not None and not any(
                u.step == step and u.model == source.name for u in ctx.director.budget.usage
            ):
                ctx.director.charge(step, source.name, float(cost), time.monotonic() - started)
        return [c.model_copy(update={"thumb": _rel(ctx, c.thumb), "path": _rel(ctx, c.path or "")}) for c in found]
    ai_failure: tuple[str, str] | None = None
    if shot.source == "ai_image" and not ctx.director.degraded:
        for source in ai_sources(ctx):
            # Replicate and fal draw several images per request for under a cent each; OpenRouter models get one.
            count = min(n, getattr(source, "max_batch", 1))
            if not ctx.director.can_afford("image"):
                ai_failure = ai_failure or (source.name, "director budget cap reached")
                break
            try:
                t0 = time.monotonic()
                found, cost = source.generate(
                    prompt or _ai_prompt(shot, style, canvas), count, work, f"{shot.id}-p{page}", canvas=canvas
                )
                ctx.director.charge(f"assets:{shot.id}", source.name, cost, time.monotonic() - t0)
                if found:
                    return [
                        c.model_copy(update={"thumb": _rel(ctx, c.thumb), "path": _rel(ctx, c.path or "")})
                        for c in found
                    ]
            except ProviderError as exc:
                ai_failure = ai_failure or (source.name, str(exc)[:300])
                notes.append(f"{shot.id}: {source.name} failed ({str(exc)[:120]})")
                log.warning("director: %s failed for %s: %s", source.name, shot.id, exc)
    fb_update = {"fallback_from": ai_failure[0], "fallback_reason": ai_failure[1]} if ai_failure is not None else {}
    if ctx.deps.stock is not None:
        return [
            c.model_copy(update={"thumb": _rel(ctx, c.thumb), **fb_update})
            for c in _stock(ctx, shot, query, page, exclude, n)
        ]
    if ctx.deps.fallback_media is not None:  # offline: one image per shot
        provider = ctx.deps.fallback_media
        r = provider.fetch(query, int(shot.id[1:]) + 97 * page, work, *canvas)
        prefix = "proc" if provider.name == "procedural" else provider.name
        candidate_id = f"{prefix}-{shot.id}-{page}"
        thumb = save_thumb(r.path.read_bytes(), work / "thumbs" / f"{candidate_id}.jpg", canvas)
        return [
            Candidate(
                id=candidate_id,
                source=r.provenance.source,
                kind=r.kind,
                thumb=_rel(ctx, thumb),
                path=_rel(ctx, r.path),
                license=r.provenance.license,
                **fb_update,
            )
        ]
    return []


def _user_staged_candidates(ctx: Ctx, shots: ShotList) -> dict[str, list[Candidate]] | None:
    """When library scene media or a consistent character is attached, stage them for Director shots."""
    scene_media_ids = (ctx.library_media or {}).get("scene_media_ids") if ctx.library_media else None
    if scene_media_ids and ctx.tenant_id is not None:
        from video_studio import media_library as ml
        from video_studio.pipeline import _library_object_store

        store = _library_object_store(ctx.settings)
        out: dict[str, list[Candidate]] = {}
        thumbs = ctx.job_dir / "director" / "candidates" / "thumbs"
        for i, shot in enumerate(shots.shots):
            mid = scene_media_ids[i % len(scene_media_ids)]
            try:
                asset, _clip = ml.stage_library_scene_asset(
                    ctx.settings.data_dir,
                    tenant_id=ctx.tenant_id,  # type: ignore[arg-type]
                    media_id=mid,
                    job_dir=ctx.job_dir,
                    start_ms=0,
                    duration_ms=1000,
                    asset_id=f"visual_{i:02d}",
                    object_store=store,
                )
            except ml.MediaLibraryError as exc:
                raise ProviderError(str(exc), retryable=False) from exc
            src_path = ctx.job_dir / asset.path
            thumb_rel = asset.path
            if asset.kind == "image":
                thumb = save_thumb(src_path.read_bytes(), thumbs / f"lib-{shot.id}.jpg", ctx.template.canvas)
                thumb_rel = _rel(ctx, thumb)
            out[shot.id] = [
                Candidate(
                    id=f"lib-{shot.id}-{mid}",
                    source=asset.provenance.source,
                    kind=asset.kind,  # type: ignore[arg-type]
                    thumb=thumb_rel,
                    path=asset.path,
                    license=asset.provenance.license,
                    author=asset.provenance.author,
                    url=asset.provenance.url,
                )
            ]
        return out
    if ctx.character_id is not None and ctx.tenant_id is not None:
        from video_studio import characters as ch

        try:
            staged = ch.stage_character_scenes(
                ch.characters_root(ctx.settings.data_dir),
                ctx.tenant_id,  # type: ignore[arg-type]
                str(ctx.character_id),
                ctx.job_dir / "media",
                len(shots.shots),
            )
        except ch.CharacterError as exc:
            raise ProviderError(str(exc), retryable=False) from exc
        out = {}
        thumbs = ctx.job_dir / "director" / "candidates" / "thumbs"
        for shot, res in zip(shots.shots, staged, strict=True):
            rel_path = _rel(ctx, res.path)
            thumb_rel = rel_path
            if res.kind == "image":
                thumb = save_thumb(res.path.read_bytes(), thumbs / f"char-{shot.id}.jpg", ctx.template.canvas)
                thumb_rel = _rel(ctx, thumb)
            out[shot.id] = [
                Candidate(
                    id=f"char-{shot.id}-{ctx.character_id}",
                    source=res.provenance.source,
                    kind=res.kind,  # type: ignore[arg-type]
                    thumb=thumb_rel,
                    path=rel_path,
                    license=res.provenance.license,
                    author=res.provenance.author,
                    url=res.provenance.url,
                )
            ]
        return out
    return None


def run_assets(ctx: Ctx, feedback: str) -> CandidatePool:
    shots: ShotList = ctx.artifacts["shots"]  # type: ignore[assignment]
    staged = _user_staged_candidates(ctx, shots)
    if staged is not None:
        return CandidatePool(shots=staged, notes=[])
    previous: CandidatePool | None = ctx.artifacts.get("assets")  # type: ignore[assignment]
    failed: set[str] = set()
    prior = ctx.artifacts.get("vision")
    if feedback and previous is not None and isinstance(prior, AssetSet):
        failed = {c.shot for c in prior.choices if c.dropped or c.candidate is None}
    notes: list[str] = []
    pool: dict[str, list[Candidate]] = dict(previous.shots) if previous and failed else {}

    def one(shot: Shot) -> tuple[str, list[Candidate]]:
        if shot.id in pool and shot.id not in failed:
            return shot.id, pool[shot.id]
        page = 2 if shot.id in failed else 1  # a retry looks further down the results
        ctx.note("assets", 0.0, f"searching {shot.id}: {shot.query}")
        try:
            found = candidates_for(ctx, shot, shots.style, shot.query, "", page, set(), notes)
        except ProviderError:
            if shot.id not in failed:
                raise  # the first pass needs stock; the worker retries the job later
            found = []
        return shot.id, found or pool.get(shot.id, [])  # a retry that finds nothing keeps what it had

    with ThreadPoolExecutor(WORKERS) as ex:
        results = dict(ex.map(one, shots.shots))
    return CandidatePool(shots=results, notes=notes)


def gate_assets(ctx: Ctx, pool: CandidatePool) -> GateResult:
    empty = [sid for sid, c in pool.shots.items() if not c]
    shots: ShotList = ctx.artifacts["shots"]  # type: ignore[assignment]
    if generated_images.required(ctx):
        problems = []
        if set(pool.shots) != {s.id for s in shots.shots}:
            problems.append("Generated image collection must cover every planned shot")
        for s in shots.shots:
            candidates = pool.shots.get(s.id, [])
            if len(candidates) != 1 or not owns_candidate(s.id, candidates[0]):
                problems.append(f"{s.id}: requires one generated candidate of its own")
        return checked(problems)
    by_beat: dict[str, list[str]] = {}
    for s in shots.shots:
        by_beat.setdefault(s.beat, []).append(s.id)
    bare = [b for b, ids in by_beat.items() if all(i in empty for i in ids)]
    # Empty shots are retried in the vision stage with better queries; only a beat with nothing at all fails here.
    return checked([f"no candidates found for any shot of beat {b}" for b in bare])


# --- vision QA stage -------------------------------------------------------------------------------------------


def _passes(s: CandidateScore) -> bool:
    return s.relevance >= PASS_RELEVANCE and s.quality >= PASS_QUALITY and not s.text_in_image


def _shows_subject(s: CandidateScore) -> bool:
    return s.relevance >= FALLBACK_RELEVANCE and s.quality >= PASS_QUALITY and not s.text_in_image


def judge_candidates(ctx: Ctx, shot: Shot, line: str, style, cands: list[Candidate], attempt: int) -> VisionVerdict:
    images = [_abs(ctx, c.thumb).read_bytes() for c in cands]
    user = (
        f"Shot {shot.id}. Narration at this moment: {line!r}\nIntent (what must be visible): {shot.intent}\n"
        f"Required subject: {shot.subject}\nStyle bible: {style.model_dump_json()}\n"
        f"There are {len(cands)} candidate images, index 0 first."
    )
    return ctx.director.ask(f"vision:{shot.id}:{attempt}", "vision", prompts.VISION, user, VisionVerdict, 0.0, images)


class _Judged:
    def __init__(self, shot: Shot) -> None:
        self.shot = shot
        self.ranked: list[tuple[float, Candidate]] = []  # passing candidates, best first
        self.scores: list[CandidateScore] = []
        self.queries = [shot.query]
        self.attempts = 0
        self.best: float | None = None
        self.unjudged: Candidate | None = None  # chosen without QA (cost cap or offline)
        # Clearly shows the subject but not the intended action: used only if nothing in the beat passes.
        self.fallback: list[tuple[float, Candidate]] = []


def _doodle_mode(ctx: Ctx) -> bool:
    return getattr(getattr(ctx.deps, "fallback_media", None), "name", None) == "doodle"


def _judge_doodle(ctx: Ctx, shot: Shot, line: str, style, pool: list[Candidate]) -> _Judged:
    """A bound manifest cannot be repaired by substituting another shot or query."""
    j = _Judged(shot)
    j.attempts = 1
    ctx.check_cancelled("vision")
    if len(pool) != 1 or pool[0].source != DOODLE_SOURCE or not ctx.director.can_afford("vision"):
        return j
    try:
        verdict = judge_candidates(ctx, shot, line, style, pool, 1)
    except CapReached:
        return j
    ctx.check_cancelled("vision")
    # One candidate means exactly one score at index zero; incomplete or ambiguous replies fail closed.
    if len(verdict.candidates) != 1 or verdict.candidates[0].index != 0:
        return j
    score = verdict.candidates[0]
    j.scores = [score]
    j.best = score.total
    if _passes(score):
        j.ranked = [(score.total, pool[0])]
    return j


def _judge_shot(ctx: Ctx, shot: Shot, line: str, style, pool: list[Candidate]) -> _Judged:
    if _doodle_mode(ctx):
        return _judge_doodle(ctx, shot, line, style, pool)
    j = _Judged(shot)
    max_attempts = 1 + ctx.director.config.max_retries
    cands, seen = pool, {c.id for c in pool}
    for attempt in range(1, max_attempts + 1):
        j.attempts = attempt
        if generated_images.required(ctx) and (len(cands) != 1 or not owns_candidate(shot.id, cands[0])):
            raise ProviderError(f"{shot.id}: a review requires exactly one image owned by the shot", retryable=False)
        if cands and (
            cands[0].source in {"procedural", "tenant-media-library", "character"}
            or not ctx.director.can_afford("vision")
        ):
            if generated_images.required(ctx):
                raise CapReached(f"{shot.id}: insufficient budget for mandatory image review")
            j.unjudged = cands[0]
            return j
        verdict = None
        if cands:
            try:
                verdict = judge_candidates(ctx, shot, line, style, cands, attempt)
            except CapReached:
                if generated_images.required(ctx):
                    raise
                j.unjudged = cands[0]
                return j
            except ProviderError as exc:  # e.g. the model refuses one image: search again rather than fail the job
                log.warning("director: vision check of %s failed (%s); searching again", shot.id, str(exc)[:200])
        if verdict is not None:
            if generated_images.required(ctx) and [s.index for s in verdict.candidates] != [0]:
                raise ProviderError(f"{shot.id}: image review must return one score at index zero", retryable=False)
            scored = [(s, cands[s.index]) for s in verdict.candidates if 0 <= s.index < len(cands)]
            j.scores = [s for s, _ in scored]
            j.ranked = sorted(((s.total, c) for s, c in scored if _passes(s)), key=lambda t: -t[0])
            j.fallback = sorted(
                j.fallback + [(s.total, c) for s, c in scored if _shows_subject(s)], key=lambda t: -t[0]
            )
            top = max((s.total for s, _ in scored), default=None)
            if top is not None and (j.best is None or top > j.best):
                j.best = top
            if j.ranked:
                return j
        if attempt == max_attempts:
            break
        query = (verdict.better_query.strip() if verdict and verdict.better_query.strip() else "") or (
            shot.subject or " ".join(shot.intent.split()[:3])
        )
        prompt = verdict.better_prompt if verdict and verdict.better_prompt.strip() else ""
        j.queries.append(query)
        ctx.note("vision", 0.0, f"regenerating {shot.id}: {query}")
        target = shot
        if attempt == max_attempts - 1 and shot.source != "ai_image" and ai_available(ctx) and ctx.take_ai_shot():
            # Last regeneration of a shot stock could not match: draw it instead of dropping it.
            target = shot.model_copy(update={"source": "ai_image", "prompt": prompt or shot.intent})
            j.queries[-1] = f"AI: {target.prompt[:60]}"
        try:
            cands = candidates_for(ctx, target, style, query, prompt, attempt + 1, seen, [])
        except ProviderError as exc:  # stock throttled or down: this shot keeps what it has (dropped or borrowed)
            log.warning("director: no new candidates for %s (%s)", shot.id, str(exc)[:160])
            cands = []
        seen |= {c.id for c in cands}
    return j


def _assign(judged: list[_Judged]) -> list[ShotChoice]:
    """In shot order: the best passing candidate not used yet; a used one only if the previous shot is not it."""
    used: set[str] = set()
    out: list[ShotChoice] = []
    prev: str | None = None
    for j in judged:
        base = {"shot": j.shot.id, "attempts": j.attempts, "scores": j.scores, "queries": j.queries}
        if j.unjudged is not None:
            out.append(
                ShotChoice(**base, candidate=j.unjudged, reason="chosen without vision QA (cost cap or offline)")
            )
            prev = j.unjudged.id
            used.add(prev)
            continue
        pick = next(((t, c) for t, c in j.ranked if c.id not in used), None) or next(
            ((t, c) for t, c in j.ranked if c.id != prev), None
        )
        if pick is None:
            reason = f"no candidate reached relevance {PASS_RELEVANCE:.0f} after {j.attempts} attempt(s)"
            out.append(ShotChoice(**base, candidate=None, score=j.best, dropped=True, reason=reason))
            prev = None
            continue
        out.append(ShotChoice(**base, candidate=pick[1], score=pick[0]))
        prev = pick[1].id
        used.add(prev)
    return out


def _subject_only(shots: ShotList, choices: list[ShotChoice], judged: list[_Judged]) -> list[ShotChoice]:
    """A beat with no passing shot takes its best candidate that clearly shows the subject (relevance 4-5)."""
    by_id = {j.shot.id: j for j in judged}
    ok_beats = {s.beat for s in shots.shots for c in choices if c.shot == s.id and c.candidate is not None}
    used = {c.candidate.id for c in choices if c.candidate is not None}
    out = list(choices)
    for beat in dict.fromkeys(s.beat for s in shots.shots):
        if beat in ok_beats:
            continue
        options = [
            (t, c, s.id) for s in shots.shots if s.beat == beat for t, c in by_id[s.id].fallback if c.id not in used
        ]
        if not options:
            continue
        total, cand, sid = max(options, key=lambda o: o[0])
        k = next(n for n, c in enumerate(out) if c.shot == sid)
        out[k] = out[k].model_copy(
            update={
                "candidate": cand,
                "score": total,
                "dropped": False,
                "reason": f"subject only: best match below relevance {PASS_RELEVANCE:.0f}",
            }
        )
        used.add(cand.id)
    return out


def _borrow(shots: ShotList, choices: list[ShotChoice]) -> list[ShotChoice]:
    """A beat whose shots all failed gets the nearest passing shot's clip (earlier first), if few beats need it."""
    ok = {c.shot: c for c in choices if c.candidate is not None}
    beats: dict[str, list[Shot]] = {}
    for s in shots.shots:
        beats.setdefault(s.beat, []).append(s)
    bare = [b for b, members in beats.items() if not any(s.id in ok for s in members)]
    if not bare or not ok or len(bare) > max(1, len(beats) // 3):
        return choices
    order = [s.id for s in shots.shots]
    out = list(choices)
    lent: set[str] = set()
    for b in bare:
        first = beats[b][0]
        i = order.index(first.id)
        donors = [sid for sid in order[:i][::-1] if sid in ok] + [sid for sid in order[i + 1 :] if sid in ok]
        # Nearest donor whose clip no other beat has borrowed: one clip lent twice reads as a loop.
        donor = ok[next((d for d in donors if ok[d].candidate.id not in lent), donors[0])]
        lent.add(donor.candidate.id)
        k = next(n for n, c in enumerate(out) if c.shot == first.id)
        out[k] = out[k].model_copy(
            update={
                "candidate": donor.candidate,
                "score": donor.score,
                "dropped": False,
                "reason": f"borrowed from {donor.shot}: nothing relevant found for this beat",
            }
        )
    return out


def run_vision(ctx: Ctx, feedback: str) -> AssetSet:
    from video_studio.director.shots import final_script

    shots: ShotList = ctx.artifacts["shots"]  # type: ignore[assignment]
    pool: CandidatePool = ctx.artifacts["assets"]  # type: ignore[assignment]
    script = final_script(ctx)
    done = [0]

    def judge(shot: Shot) -> _Judged:
        line = script.lines[shot.line]
        spoken = line.spoken if generated_images.required(ctx) else line.text
        j = _judge_shot(ctx, shot, spoken, shots.style, pool.shots.get(shot.id, []))
        done[0] += 1
        ctx.note("vision", done[0] / len(shots.shots), f"checked {done[0]}/{len(shots.shots)} shots")
        return j

    if generated_images.required(ctx):
        # Each review can spend on both a judge and a replacement image. Settle them against
        # the same Director budget before admitting the next shot. Initial images still run in parallel.
        judged = [judge(s) for s in shots.shots]
    else:
        with ThreadPoolExecutor(WORKERS) as ex:
            judged = list(ex.map(judge, shots.shots))
    choices = _assign(judged)
    if not _doodle_mode(ctx) and not generated_images.required(ctx):
        choices = _borrow(shots, _subject_only(shots, choices, judged))

    def fetch(choice: ShotChoice) -> ShotChoice:
        c = choice.candidate
        if c is None:
            return choice
        if generated_images.required(ctx):
            filename, digest = stage_image(ctx.job_dir, choice.shot, c)
            return choice.model_copy(update={"file": filename, "sha256": digest})
        if c.path:
            path = _abs(ctx, c.path)
        else:
            assert ctx.deps.stock is not None
            path = ctx.deps.stock.fetch(c, ctx.job_dir / "media")
        return choice.model_copy(update={"file": _rel(ctx, path), "sha256": _sha256(path)})

    with ThreadPoolExecutor(WORKERS) as ex:
        choices = list(ex.map(fetch, choices))
    return AssetSet(choices=choices)


def gate_vision(ctx: Ctx, assets: AssetSet) -> GateResult:
    shots: ShotList = ctx.artifacts["shots"]  # type: ignore[assignment]
    if generated_images.required(ctx):
        expected = [s.id for s in shots.shots]
        problems = (
            []
            if expected and [c.shot for c in assets.choices] == expected
            else ["Generated image review must cover each planned shot in order"]
        )
        digests = set()
        for c in assets.choices:
            if (
                c.candidate is None
                or not owns_candidate(c.shot, c.candidate)
                or c.dropped
                or c.reason
                or c.file != f"media/{c.candidate.id}.png"
                or not re.fullmatch(r"[a-f0-9]{64}", c.sha256 or "")
                or c.sha256 in digests
                or len(c.scores) != 1
                or c.scores[0].index != 0
                or not _passes(c.scores[0])
                or c.score != c.scores[0].total
            ):
                problems.append(f"{c.shot}: requires its own distinct image with a passing vision review")
            digests.add(c.sha256)
        return checked(problems)
    if _doodle_mode(ctx):
        # No degraded, borrowed, dropped, or subject-only approval for a fixed illustration manifest.
        expected = [s.id for s in shots.shots]
        if not expected or [c.shot for c in assets.choices] != expected:
            gate = checked(["doodle vision must cover every planned shot in order"])
            gate.final = True
            return gate
        problems = [
            f"{c.shot}: bound illustration did not pass vision QA"
            for c in assets.choices
            if c.candidate is None
            or c.candidate.source != DOODLE_SOURCE
            or c.dropped
            or c.reason
            or len(c.scores) != 1
            or c.scores[0].index != 0
            or not _passes(c.scores[0])
            or c.score != c.scores[0].total
        ]
        gate = checked(problems)
        gate.threshold = PASS_RELEVANCE
        gate.final = bool(problems)  # The same bound manifest cannot be repaired by regenerating assets.
        if not problems:
            gate.score = round(sum(c.score for c in assets.choices if c.score is not None) / len(expected), 2)
        return gate
    ok = {c.shot for c in assets.choices if c.candidate is not None}
    problems = []
    beats: dict[str, list[Shot]] = {}
    for s in shots.shots:
        beats.setdefault(s.beat, []).append(s)
    for beat, members in beats.items():
        if not any(s.id in ok for s in members):
            ids = {s.id for s in members}
            tried = "; ".join(f"{c.shot}: {', '.join(c.queries)}" for c in assets.choices if c.shot in ids)
            problems.append(f"no relevant visual found for beat {beat} (tried {tried})")
    scores = [c.score for c in assets.choices if c.score is not None and c.candidate is not None]
    gate = checked(problems)
    gate.score = round(sum(scores) / len(scores), 2) if scores else None
    gate.threshold = PASS_RELEVANCE
    gate.degraded = not scores
    notes = [
        f"{c.shot}: {c.reason}" for c in assets.choices if c.dropped or c.reason.startswith(("borrowed", "subject"))
    ]
    gate.problems = gate.problems + notes
    return gate
