"""Provider protocols, offline deterministic provider, opt-in HTTP provider, and tenant-scoped helpers.

Every external network or paid capability in ``video_studio.intel`` sits behind a Protocol here.
Tests and offline callers use :class:`OfflineIntelProvider`, which makes zero network calls,
reads no environment variables, and produces deterministic outputs from SHA-256 hashes of inputs.
"""

import hashlib
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import httpx
from PIL import Image, ImageDraw

from video_studio.config import Settings, get_settings
from video_studio.providers.base import ProviderError
from video_studio.tenant_secrets import SecretError, open_, seal

_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9_@-]+")

_OFFLINE_PALETTES: tuple[tuple[tuple[int, int, int], tuple[int, int, int]], ...] = (
    ((24, 40, 72), (240, 168, 32)),
    ((16, 72, 88), (248, 208, 120)),
    ((48, 20, 80), (232, 72, 152)),
    ((12, 52, 40), (112, 224, 184)),
    ((32, 28, 76), (96, 164, 248)),
    ((68, 16, 16), (248, 144, 64)),
)


def _seed(text: str) -> int:
    return int.from_bytes(hashlib.sha256(text.encode("utf-8")).digest()[:8], "big")


def safe_slug(raw: str, *, fallback: str = "default") -> str:
    """Return a single filesystem-safe path component with no traversal characters."""
    cleaned = _SAFE_TOKEN_RE.sub("_", (raw or "").strip()).strip("._")
    if not cleaned or cleaned in {".", ".."}:
        return fallback
    return cleaned[:120]


def tenant_intel_dir(data_dir: Path, tenant_id: uuid.UUID, *parts: str) -> Path:
    """Build a verified path inside ``<data_dir>/tenants/<tenant_id>/intel/``."""
    if not isinstance(tenant_id, uuid.UUID):
        tenant_id = uuid.UUID(str(tenant_id))
    base = (Path(data_dir) / "tenants" / str(tenant_id) / "intel").resolve()
    target = base
    for part in parts:
        seg = safe_slug(part, fallback="")
        if not seg:
            raise ValueError(f"invalid path segment {part!r} for tenant intel path")
        target = (target / seg).resolve()
    if not target.is_relative_to(base):
        raise ValueError("resolved path escapes tenant intel directory")
    return target


def seal_tenant_api_key(
    tenant_id: uuid.UUID,
    plaintext: str,
    *,
    settings: Settings | None = None,
) -> str:
    """Seal a per-tenant intel provider credential using ``video_studio.tenant_secrets``."""
    if not plaintext or not plaintext.strip():
        raise ProviderError("cannot seal an empty credential", retryable=False)
    cfg = settings if settings is not None else get_settings()
    try:
        return seal(cfg.signing_secret, tenant_id, plaintext.strip())
    except SecretError as exc:
        raise ProviderError(str(exc), retryable=False) from exc


def open_tenant_api_key(
    tenant_id: uuid.UUID,
    sealed: str,
    *,
    settings: Settings | None = None,
) -> str:
    """Open a per-tenant intel provider credential bound to ``tenant_id``."""
    if not sealed or not sealed.strip():
        raise ProviderError("tenant credential is not configured", retryable=False)
    cfg = settings if settings is not None else get_settings()
    try:
        return open_(cfg.signing_secret, tenant_id, sealed.strip())
    except SecretError as exc:
        raise ProviderError(str(exc), retryable=False) from exc


@dataclass(frozen=True)
class ReferenceVideo:
    """Fetched metadata, transcript segments, scene cuts, and sampled frames for one reference video."""

    video_id: str
    source_url: str
    title: str
    channel: str
    duration_s: float
    transcript: list[dict[str, Any]]
    scene_times: list[float]
    frame_paths: list[Path]
    tags: list[str] = field(default_factory=list)
    categories: list[str] = field(default_factory=list)
    view_count: int = 0
    like_count: int | None = None
    upload_date: str = ""
    fps: float | None = None


@runtime_checkable
class ReferenceVideoProvider(Protocol):
    """Fetches metadata, transcript, scene cuts, and sampled frames for a reference video."""

    name: str

    def fetch_reference_video(
        self,
        url_or_id: str,
        work_dir: Path,
        *,
        sample_frames: int = 12,
        scene_threshold: float = 0.10,
    ) -> ReferenceVideo: ...


@runtime_checkable
class AutocompleteProvider(Protocol):
    """Expands a seed phrase into ranked search-autocomplete suggestions."""

    name: str

    def suggest(self, seed: str, *, lang: str = "en") -> list[str]: ...


@runtime_checkable
class DemandProvider(Protocol):
    """Fetches search-demand trend series and related queries for keywords."""

    name: str

    def fetch_trend(
        self,
        keyword: str,
        *,
        geo: str = "US",
        timeframe: str = "past_12_months",
    ) -> dict[str, Any]: ...

    def fetch_related_queries(self, keyword: str, *, geo: str = "US") -> list[str]: ...


@runtime_checkable
class CohortProvider(Protocol):
    """Fetches channel transcript batches and channel video listings for cohort analysis."""

    name: str

    def fetch_channel_transcripts(
        self,
        channel_url: str,
        *,
        top_n: int = 20,
        language: str = "en",
    ) -> list[dict[str, Any]]: ...

    def fetch_channel_videos(self, channel_id: str) -> list[dict[str, Any]]: ...


@runtime_checkable
class IntelProvider(
    ReferenceVideoProvider,
    AutocompleteProvider,
    DemandProvider,
    CohortProvider,
    Protocol,
):
    """Full intelligence provider covering reference video, autocomplete, demand, and cohort data."""


class OfflineIntelProvider:
    """Deterministic offline intelligence provider requiring no network and no credentials."""

    name = "offline"

    def fetch_reference_video(
        self,
        url_or_id: str,
        work_dir: Path,
        *,
        sample_frames: int = 12,
        scene_threshold: float = 0.10,
    ) -> ReferenceVideo:
        cleaned = (url_or_id or "").strip()
        if not cleaned:
            raise ProviderError("reference video identifier must not be empty", retryable=False)
        if sample_frames < 0:
            raise ProviderError("sample_frames must be non-negative", retryable=False)
        if not (0.0 < scene_threshold <= 1.0):
            raise ProviderError("scene_threshold must be in (0, 1]", retryable=False)

        seed = _seed(cleaned)
        vid = safe_slug(cleaned[-11:], fallback="offline_vid")[:11]
        duration_s = float(180 + (seed % 420))
        seg_count = max(6, int(duration_s // 15))
        seg_dur = round(duration_s / seg_count, 2)

        transcript: list[dict[str, Any]] = []
        cursor = 0.0
        for idx in range(seg_count):
            pause = 2.5 if idx > 0 and idx % 4 == 0 else 0.2
            start = round(cursor, 2)
            dur = max(1.0, round(seg_dur - pause, 2))
            lead = "How does this change the outcome?" if idx == 0 else f"Section {idx + 1} explores key mechanics"
            transcript.append(
                {
                    "start": start,
                    "duration": dur,
                    "text": f"{lead} with practical examples and clear steps for builders.",
                }
            )
            cursor += dur + pause

        cut_step = max(8.0, round(duration_s / max(4, int(1.0 / scene_threshold)), 2))
        scene_times = [round(cut_step * i, 2) for i in range(1, int(duration_s // cut_step) + 1)]

        frames_dir = Path(work_dir) / "frames"
        frames_dir.mkdir(parents=True, exist_ok=True)
        primary, accent = _OFFLINE_PALETTES[seed % len(_OFFLINE_PALETTES)]
        frame_paths: list[Path] = []
        for idx in range(sample_frames):
            img = Image.new("RGB", (64, 36), primary)
            draw = ImageDraw.Draw(img)
            band_w = 16 + ((seed + idx * 7) % 24)
            draw.rectangle([0, 0, band_w, 36], fill=accent)
            fp = frames_dir / f"frame_{idx:03d}.png"
            img.save(fp, format="PNG")
            frame_paths.append(fp)

        return ReferenceVideo(
            video_id=vid,
            source_url=cleaned if cleaned.startswith("http") else f"https://example.invalid/watch?v={vid}",
            title=f"Reference Study: {vid}",
            channel="Offline Reference Channel",
            duration_s=duration_s,
            transcript=transcript,
            scene_times=scene_times,
            frame_paths=frame_paths,
            tags=["reference", "offline"],
            categories=["Education"],
            view_count=1000 + (seed % 50_000),
            like_count=50 + (seed % 2_000),
            upload_date="20260115",
            fps=30.0,
        )

    def suggest(self, seed: str, *, lang: str = "en") -> list[str]:
        base = re.sub(r"\s+", " ", (seed or "").strip())
        if not base:
            return []
        h = _seed(f"{base}|{lang}")
        suffixes = (
            "for beginners step by step",
            "common mistakes to avoid",
            "practical workflow guide",
            "complete breakdown explained",
            "tools and setup comparison",
        )
        offset = h % len(suffixes)
        ordered = suffixes[offset:] + suffixes[:offset]
        return [f"{base} {suffix}" for suffix in ordered]

    def fetch_trend(
        self,
        keyword: str,
        *,
        geo: str = "US",
        timeframe: str = "past_12_months",
    ) -> dict[str, Any]:
        clean = (keyword or "").strip()
        if not clean:
            raise ProviderError("keyword must not be empty", retryable=False)
        h = _seed(f"{clean}|{geo}|{timeframe}")
        base_level = 25 + (h % 55)
        drift = ((h >> 8) % 21 - 10) / 10.0
        series: list[dict[str, Any]] = []
        for idx in range(13):
            val = max(1.0, min(100.0, round(base_level + drift * idx, 1)))
            series.append(
                {
                    "date": f"2026-01-{idx + 1:02d}",
                    "value": val,
                    "partial": idx == 12,
                }
            )
        return {
            "type": "offline_trend",
            "keyword": clean,
            "geo": geo,
            "timeframe": timeframe,
            "granularity": "week",
            "stale": False,
            "series": series,
        }

    def fetch_related_queries(self, keyword: str, *, geo: str = "US") -> list[str]:
        clean = (keyword or "").strip()
        if not clean:
            raise ProviderError("keyword must not be empty", retryable=False)
        h = _seed(f"related|{clean}|{geo}")
        variants = (
            f"{clean} tutorial",
            f"{clean} checklist",
            f"best {clean} approach",
            f"how {clean} works",
        )
        cut = h % len(variants)
        return list(variants[cut:] + variants[:cut])

    def fetch_channel_transcripts(
        self,
        channel_url: str,
        *,
        top_n: int = 20,
        language: str = "en",
    ) -> list[dict[str, Any]]:
        clean = (channel_url or "").strip()
        if not clean:
            raise ProviderError("channel_url must not be empty", retryable=False)
        count = max(1, min(int(top_n), 50))
        h = _seed(f"cohort|{clean}|{language}")
        slug = safe_slug(clean.rsplit("/", 1)[-1], fallback="channel")
        records: list[dict[str, Any]] = []
        for idx in range(count):
            duration_s = 480 + ((h + idx * 37) % 360)
            seg_n = max(10, duration_s // 6)
            words_per_seg = 14 + ((h + idx) % 3)
            segs = [
                {
                    "start": float(s * 6),
                    "duration": 5.5,
                    "text": " ".join(["word"] * words_per_seg),
                }
                for s in range(seg_n)
            ]
            records.append(
                {
                    "video_id": f"vid_{idx:03d}_{h & 0xFFFF:04x}",
                    "title": f"Deep Dive {idx + 1} — {slug}",
                    "channel_id": f"UC_{slug[:16]}",
                    "channel_name": f"Channel {slug}",
                    "duration_seconds": duration_s,
                    "view_count": 1_000 * (count - idx),
                    "published_at": f"2026-08-{(idx % 28) + 1:02d}T12:00:00Z",
                    "is_auto_generated": idx % 2 == 0,
                    "status": "success",
                    "language": language,
                    "transcript": segs,
                }
            )
        return records

    def fetch_channel_videos(self, channel_id: str) -> list[dict[str, Any]]:
        clean = (channel_id or "").strip()
        if not clean:
            raise ProviderError("channel_id must not be empty", retryable=False)
        h = _seed(f"videos|{clean}")
        ages = ("2 days ago", "5 days ago", "14 days ago", "45 days ago")
        records: list[dict[str, Any]] = []
        for idx in range(8):
            views = 800 + ((h + idx * 401) % 9_000)
            records.append(
                {
                    "video_id": f"{safe_slug(clean)[:8]}_{idx:02d}",
                    "title": f"Episode {idx + 1}: Core Concepts",
                    "author": clean,
                    "channel_id": clean,
                    "number_of_views": views,
                    "video_length": "12:30",
                    "published_time": ages[idx % len(ages)],
                }
            )
        return records


class HttpIntelProvider:
    """Opt-in HTTP provider for paid/networked intelligence endpoints.

    Paid stages require ``allow_paid=True`` and a tenant-sealed API credential opened via
    :func:`open_tenant_api_key` (never process environment variables). All failures surface as
    :class:`ProviderError` with ``retryable`` set appropriately.
    """

    name = "http"

    def __init__(
        self,
        *,
        tenant_id: uuid.UUID,
        allow_paid: bool = False,
        sealed_api_key: str | None = None,
        api_base_url: str = "",
        suggest_url: str = "https://suggestqueries.google.com/complete/search",
        allow_network_suggest: bool = False,
        paid_suggest: bool = False,
        settings: Settings | None = None,
        client: httpx.Client | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        self.tenant_id = uuid.UUID(str(tenant_id))
        self.allow_paid = allow_paid
        self._sealed_api_key = sealed_api_key
        self.api_base_url = api_base_url.strip().rstrip("/")
        self.suggest_url = suggest_url.strip()
        self.allow_network_suggest = allow_network_suggest or allow_paid
        self.paid_suggest = paid_suggest
        self._settings = settings
        self._client = client
        self.timeout_s = timeout_s

    def _require_paid_headers(self) -> dict[str, str]:
        if not self.allow_paid:
            raise ProviderError(
                "paid intel stage is opt-in; pass allow_paid=True to enable external paid calls",
                retryable=False,
            )
        if not self.api_base_url:
            raise ProviderError("intel api_base_url is not configured", retryable=False)
        token = open_tenant_api_key(self.tenant_id, self._sealed_api_key or "", settings=self._settings)
        return {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    def _request_json(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
    ) -> Any:
        try:
            if self._client is not None:
                resp = self._client.request(
                    method,
                    url,
                    headers=headers,
                    params=params,
                    json=json_body,
                    timeout=self.timeout_s,
                )
            else:
                with httpx.Client(timeout=self.timeout_s) as client:
                    resp = client.request(
                        method,
                        url,
                        headers=headers,
                        params=params,
                        json=json_body,
                    )
        except httpx.TimeoutException as exc:
            raise ProviderError(f"intel request timed out: {exc}", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise ProviderError(f"intel transport error: {exc}", retryable=True) from exc

        status = resp.status_code
        if status == 429 or status >= 500:
            raise ProviderError(f"intel upstream returned HTTP {status}", retryable=True)
        if status >= 400:
            raise ProviderError(f"intel upstream rejected request with HTTP {status}", retryable=False)
        try:
            return resp.json()
        except ValueError as exc:
            raise ProviderError("intel upstream returned invalid JSON", retryable=False) from exc

    def suggest(self, seed: str, *, lang: str = "en") -> list[str]:
        if not self.allow_network_suggest:
            raise ProviderError(
                "network autocomplete is opt-in; pass allow_network_suggest=True or use OfflineIntelProvider",
                retryable=False,
            )
        clean = (seed or "").strip()
        if not clean:
            return []
        if self.paid_suggest:
            data = self._request_json(
                "GET",
                f"{self.api_base_url}/v1/suggest",
                headers=self._require_paid_headers(),
                params={"seed": clean, "language": lang},
            )
            if not isinstance(data, dict) or not isinstance(data.get("suggestions"), list):
                raise ProviderError("unexpected suggestion response shape", retryable=False)
            return [entry.strip() for entry in data["suggestions"][:50] if isinstance(entry, str) and entry.strip()]
        data = self._request_json(
            "GET",
            self.suggest_url,
            headers={"User-Agent": "VideoStudioIntel/1.0"},
            params={"client": "firefox", "ds": "yt", "hl": lang, "q": clean},
        )
        if not (isinstance(data, list) and len(data) >= 2 and isinstance(data[1], list)):
            return []
        return [entry.strip() for entry in data[1] if isinstance(entry, str) and entry.strip()]

    def fetch_trend(
        self,
        keyword: str,
        *,
        geo: str = "US",
        timeframe: str = "past_12_months",
    ) -> dict[str, Any]:
        clean = (keyword or "").strip()
        if not clean:
            raise ProviderError("keyword must not be empty", retryable=False)
        headers = self._require_paid_headers()
        payload = self._request_json(
            "GET",
            f"{self.api_base_url}/v1/trend",
            headers=headers,
            params={"keyword": clean, "geo": geo, "timeframe": timeframe},
        )
        if isinstance(payload, dict):
            items = payload.get("items")
            if isinstance(items, list) and items and isinstance(items[0], dict):
                return items[0]
            return payload
        raise ProviderError("unexpected trend response shape", retryable=False)

    def fetch_related_queries(self, keyword: str, *, geo: str = "US") -> list[str]:
        clean = (keyword or "").strip()
        if not clean:
            raise ProviderError("keyword must not be empty", retryable=False)
        headers = self._require_paid_headers()
        payload = self._request_json(
            "GET",
            f"{self.api_base_url}/v1/related-queries",
            headers=headers,
            params={"keyword": clean, "geo": geo},
        )
        item = payload.get("items", [payload])[0] if isinstance(payload, dict) and payload.get("items") else payload
        if not isinstance(item, dict):
            return []
        for key in ("queries", "related", "items", "results"):
            entries = item.get(key)
            if isinstance(entries, list):
                out: list[str] = []
                for entry in entries:
                    if isinstance(entry, str) and entry.strip():
                        out.append(entry.strip())
                    elif isinstance(entry, dict):
                        text = entry.get("query") or entry.get("title") or entry.get("keyword")
                        if isinstance(text, str) and text.strip():
                            out.append(text.strip())
                return out
        return []

    def fetch_channel_transcripts(
        self,
        channel_url: str,
        *,
        top_n: int = 20,
        language: str = "en",
    ) -> list[dict[str, Any]]:
        clean = (channel_url or "").strip()
        if not clean:
            raise ProviderError("channel_url must not be empty", retryable=False)
        headers = self._require_paid_headers()
        payload = self._request_json(
            "POST",
            f"{self.api_base_url}/v1/channel-transcripts",
            headers=headers,
            json_body={
                "channel_url": clean,
                "max_videos": max(1, min(int(top_n), 200)),
                "language": language,
                "include_transcript_text": False,
            },
        )
        if not isinstance(payload, list):
            raise ProviderError("unexpected channel transcripts response shape", retryable=False)
        return [row for row in payload if isinstance(row, dict)]

    def fetch_channel_videos(self, channel_id: str) -> list[dict[str, Any]]:
        clean = (channel_id or "").strip()
        if not clean:
            raise ProviderError("channel_id must not be empty", retryable=False)
        headers = self._require_paid_headers()
        payload = self._request_json(
            "GET",
            f"{self.api_base_url}/v1/channel-videos",
            headers=headers,
            params={"channel_id": clean},
        )
        if isinstance(payload, dict) and isinstance(payload.get("videos"), list):
            return [row for row in payload["videos"] if isinstance(row, dict)]
        if isinstance(payload, list):
            return [row for row in payload if isinstance(row, dict)]
        raise ProviderError("unexpected channel videos response shape", retryable=False)

    def fetch_reference_video(
        self,
        url_or_id: str,
        work_dir: Path,
        *,
        sample_frames: int = 12,
        scene_threshold: float = 0.10,
    ) -> ReferenceVideo:
        clean = (url_or_id or "").strip()
        if not clean:
            raise ProviderError("reference video identifier must not be empty", retryable=False)
        headers = self._require_paid_headers()
        payload = self._request_json(
            "POST",
            f"{self.api_base_url}/v1/reference-video",
            headers=headers,
            json_body={
                "url": clean,
                "sample_frames": sample_frames,
                "scene_threshold": scene_threshold,
            },
        )
        if not isinstance(payload, dict) or not payload.get("video_id"):
            raise ProviderError("unexpected reference video response shape", retryable=False)
        Path(work_dir).mkdir(parents=True, exist_ok=True)
        return ReferenceVideo(
            video_id=str(payload["video_id"]),
            source_url=str(payload.get("source_url") or clean),
            title=str(payload.get("title") or ""),
            channel=str(payload.get("channel") or ""),
            duration_s=float(payload.get("duration_s") or 0.0),
            transcript=[s for s in payload.get("transcript", []) if isinstance(s, dict)],
            scene_times=[float(t) for t in payload.get("scene_times", [])],
            frame_paths=[],
            tags=[str(t) for t in payload.get("tags", [])],
            categories=[str(c) for c in payload.get("categories", [])],
            view_count=int(payload.get("view_count") or 0),
            like_count=int(payload["like_count"]) if payload.get("like_count") is not None else None,
            upload_date=str(payload.get("upload_date") or ""),
            fps=float(payload["fps"]) if payload.get("fps") is not None else None,
        )
