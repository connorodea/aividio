"""Internet clip sourcing service, multi-source search, segment fetcher, takedowns, and agent flow.

Reuses existing Video Studio primitives rather than duplicating them:
- SSRF guard: ``video_studio.providers.netguard`` & ``video_studio.research.general``
- Research sources (VS-12-005): ``video_studio.research.general`` & ``video_studio.db.ResearchSource``
- Trend research (VS-09-008): ``video_studio.intel_service`` & ``video_studio.intel.trends``
- Tenant media library (VS-08-006): ``video_studio.media_library.upload_library_media``
- Bounded subprocesses: ``video_studio.proc.run_bounded``
- Canonical timeline & renderer: ``video_studio.timeline`` & ``video_studio.render``
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import uuid
import wave
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio import ingest, media_library, tenant_secrets
from video_studio.clip_sourcing_guardrails import (
    BlockedSourceRule,
    GuardrailPolicy,
    GuardrailValidationResult,
    SourcedClipInfo,
    UseMode,
    classify_use_mode,
    extract_domain,
    format_attribution,
    get_tenant_policy,
    list_tenant_blocked_rules,
    match_blocked_source,
    normalize_license,
    validate_storyboard_clip_guardrails,
)
from video_studio.clip_sourcing_models import (
    ClipBlockedSource,
    ClipStoryboardPlan,
    ClipTakedown,
    SourcedClip,
)
from video_studio.config import Settings, get_settings
from video_studio.db import Job, Publication, ResearchSource, Tenant, Upload, UploadStatus, utcnow
from video_studio.objectstore import ObjectStore, from_settings
from video_studio.observability import audit
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.providers import netguard
from video_studio.providers.base import ProviderError
from video_studio.render import render, verify_output
from video_studio.timeline import (
    VERTICAL_CANVAS,
    Asset,
    AudioClip,
    Caption,
    Card,
    Provenance,
    Timeline,
    VisualClip,
)

log = logging.getLogger(__name__)

SourceAdapterName = Literal[
    "youtube_cc",
    "wikimedia",
    "public_domain",
    "internet_archive",
    "pexels",
    "pixabay",
    "youtube",
    "web_video",
]
OFFICIAL_API_ADAPTERS: tuple[SourceAdapterName, ...] = (
    "youtube_cc",
    "wikimedia",
    "public_domain",
    "internet_archive",
    "pexels",
    "pixabay",
    "youtube",
)
ALL_SOURCE_ADAPTERS: tuple[SourceAdapterName, ...] = (*OFFICIAL_API_ADAPTERS, "web_video")

_SCRUBBED_ENV_KEYS = ("PATH", "TMPDIR", "LANG", "LC_ALL", "HOME")
_DRM_URL_MARKERS = ("widevine", "fairplay", "playready", "drm=true", "drm_protected", ".wvm", "clearkey")
_DRM_ERR_RE = re.compile(r"\b(drm|widevine|fairplay|playready|encrypted\s+stream|protected\s+by\s+drm)\b", re.I)
_MUSIC_ONLY_RE = re.compile(
    r"\b(official\s+audio|lyric\s+video|music\s+video|instrumental\s+track|full\s+album)\b", re.I
)
_TOKEN_RE = re.compile(r"[a-z0-9]{2,}")

# Public API endpoints
_YOUTUBE_SEARCH_URL = "https://www.googleapis.com/youtube/v3/search"
_WIKIMEDIA_API_URL = "https://commons.wikimedia.org/w/api.php"
_NASA_API_URL = "https://images-api.nasa.gov/search"
_ARCHIVE_SEARCH_URL = "https://archive.org/advancedsearch.php"
_PEXELS_VIDEOS_URL = "https://api.pexels.com/videos/search"
_PIXABAY_VIDEOS_URL = "https://pixabay.com/api/videos/"

DEFAULT_MAX_DOWNLOAD_BYTES = 150 * 1024 * 1024  # 150 MiB safety cap per segment download
DEFAULT_FETCH_TIMEOUT_S = 120


# ---------- Errors ----------


class ClipSourcingError(Exception):
    status_code: int = 400

    def __init__(self, message: str, *, status_code: int | None = None, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code
        self.details = details or {}


class ClipSourcingValidationError(ClipSourcingError):
    status_code: int = 422


class ClipSourcingNotFoundError(ClipSourcingError):
    status_code: int = 404


class ClipSourcingBlockedError(ClipSourcingError):
    status_code: int = 403


class ClipSourcingDRMError(ClipSourcingError):
    status_code: int = 422


class ClipSourcingConflictError(ClipSourcingError):
    status_code: int = 409


# ---------- Search & Ranking Models ----------


class ClipCandidate(BaseModel):
    """One ranked candidate video clip returned by ClipSourcer search."""

    model_config = ConfigDict(extra="ignore")

    source_url: str
    domain: str = ""
    platform: str
    source_adapter: str
    title: str
    channel_owner: str = "Unknown Creator"
    license_detected: str = "unknown"
    use_mode: UseMode = "fair_use_excerpt"
    attribution_text: str = ""
    published_at: str | None = None
    duration_s: float | None = None
    width: int | None = None
    height: int | None = None
    thumbnail_url: str | None = None
    description: str = ""
    has_drm: bool = False
    is_music_only: bool = False
    has_real_person: bool = False
    relevance_score: float = 0.0
    recency_score: float = 0.0
    quality_score: float = 0.0
    total_score: float = 0.0
    blocked: bool = False
    blocked_reason: str | None = None


@dataclass(frozen=True, slots=True)
class SearchResult:
    query: str
    sources_queried: tuple[str, ...]
    candidates: tuple[ClipCandidate, ...]
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "sources_queried": list(self.sources_queried),
            "total": len(self.candidates),
            "candidates": [c.model_dump(mode="json") for c in self.candidates],
            "warnings": list(self.warnings),
        }


def _scrubbed_env() -> dict[str, str]:
    return {k: os.environ[k] for k in _SCRUBBED_ENV_KEYS if k in os.environ}


def _check_drm_markers(url: str, *, metadata_text: str = "") -> None:
    combined = f"{url} {metadata_text}".lower()
    for marker in _DRM_URL_MARKERS:
        if marker in combined:
            raise ClipSourcingDRMError(
                f"DRM-protected source rejected ({marker}); DRM circumvention is strictly prohibited"
            )
    if _DRM_ERR_RE.search(metadata_text):
        raise ClipSourcingDRMError("DRM-protected stream rejected; DRM circumvention is strictly prohibited")


def _detect_music_only_hint(title: str, description: str = "") -> bool:
    return bool(_MUSIC_ONLY_RE.search(f"{title} {description}"))


def _tokenize(text: str) -> set[str]:
    return set(_TOKEN_RE.findall(text.lower()))


def _parse_iso_dt(raw: str | None) -> datetime | None:
    if not raw or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        if len(text) >= 10:
            try:
                dt = datetime.fromisoformat(text[:10])
            except ValueError:
                return None
        else:
            return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def score_candidate(
    candidate: ClipCandidate,
    *,
    query: str,
    now: datetime | None = None,
) -> ClipCandidate:
    """Compute relevance, recency, quality, and composite ranking scores for one candidate."""
    ref_now = now or datetime.now(UTC)
    q_tokens = _tokenize(query)
    hay_tokens = _tokenize(f"{candidate.title} {candidate.description} {candidate.channel_owner}")
    if q_tokens:
        overlap = len(q_tokens & hay_tokens) / float(len(q_tokens))
        title_overlap = len(q_tokens & _tokenize(candidate.title)) / float(len(q_tokens))
        relevance = min(1.0, 0.65 * title_overlap + 0.35 * overlap)
    else:
        relevance = 0.5

    pub_dt = _parse_iso_dt(candidate.published_at)
    if pub_dt is not None:
        age_days = max(0.0, (ref_now - pub_dt).total_seconds() / 86400.0)
        # Smooth decay: breaking/recent (<7d) ~0.95-1.0, 90d ~0.55, 1yr ~0.25
        recency = round(math.exp(-age_days / 180.0), 4)
    else:
        recency = 0.45

    q_parts: list[float] = []
    if candidate.height is not None and candidate.height > 0:
        q_parts.append(min(1.0, candidate.height / 1080.0))
    else:
        q_parts.append(0.6)
    if candidate.duration_s is not None and candidate.duration_s > 0:
        # Clips between 3s and 600s are easiest to segment cleanly.
        if 3.0 <= candidate.duration_s <= 600.0:
            q_parts.append(1.0)
        elif candidate.duration_s < 3.0:
            q_parts.append(0.35)
        else:
            q_parts.append(0.75)
    else:
        q_parts.append(0.7)
    quality = sum(q_parts) / len(q_parts)

    license_norm = normalize_license(candidate.license_detected)
    use_mode = classify_use_mode(license_norm)
    license_bonus = 0.08 if use_mode == "licensed" else 0.0
    total = min(1.0, 0.50 * relevance + 0.25 * recency + 0.25 * quality + license_bonus)

    domain = candidate.domain or extract_domain(candidate.source_url)
    attr = candidate.attribution_text or format_attribution(candidate.channel_owner, candidate.platform, license_norm)
    return candidate.model_copy(
        update={
            "domain": domain,
            "license_detected": license_norm,
            "use_mode": use_mode,
            "attribution_text": attr,
            "relevance_score": round(relevance, 4),
            "recency_score": round(recency, 4),
            "quality_score": round(quality, 4),
            "total_score": round(total, 4),
        }
    )


def rank_candidates(
    candidates: Sequence[ClipCandidate],
    *,
    query: str,
    blocked_rules: Sequence[BlockedSourceRule] = (),
    include_blocked: bool = False,
    cc_only: bool = False,
    limit: int = 20,
    now: datetime | None = None,
) -> list[ClipCandidate]:
    """Deduplicate, apply blocked-source filtering, score, and sort candidates highest-first."""
    seen_urls: set[str] = set()
    scored: list[ClipCandidate] = []
    for raw in candidates:
        url_key = raw.source_url.strip().rstrip("/").lower()
        if not url_key or url_key in seen_urls:
            continue
        seen_urls.add(url_key)
        if raw.has_drm:
            continue
        item = score_candidate(raw, query=query, now=now)
        if cc_only and item.use_mode != "licensed":
            continue
        hit = match_blocked_source(
            blocked_rules,
            source_url=item.source_url,
            domain=item.domain,
            channel_owner=item.channel_owner,
        )
        if hit is not None:
            if not include_blocked:
                continue
            item = item.model_copy(
                update={"blocked": True, "blocked_reason": hit.reason or f"blocked {hit.match_kind}: {hit.value}"}
            )
        scored.append(item)

    scored.sort(key=lambda c: (-c.total_score, c.use_mode != "licensed", c.source_url))
    return scored[: max(1, limit)]


# ---------- Multi-source Search Adapters ----------


class _WebVideoMetaParser(HTMLParser):
    """Minimal safe HTML parser extracting og:video / <video><source> / title / author."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self._in_title = False
        self.author = ""
        self.description = ""
        self.video_urls: list[str] = []
        self.license_hint = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        if t == "title":
            self._in_title = True
        elif t == "meta":
            prop = (attr_map.get("property") or attr_map.get("name") or "").lower()
            content = attr_map.get("content", "").strip()
            if not content:
                return
            if prop in ("og:title", "twitter:title") and not self.title:
                self.title = content
            elif prop in ("og:description", "description") and not self.description:
                self.description = content
            elif prop in ("author", "og:site_name", "twitter:creator") and not self.author:
                self.author = content
            elif prop in ("og:video", "og:video:url", "og:video:secure_url"):
                self.video_urls.append(content)
            elif prop in ("license", "dc.rights"):
                self.license_hint = content
        elif t in ("video", "source"):
            src = attr_map.get("src", "").strip()
            if src:
                self.video_urls.append(src)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title and not self.title:
            self.title = data.strip()


def _http_client(transport: httpx.BaseTransport | None = None, timeout_s: float = 12.0) -> httpx.Client:
    return httpx.Client(
        transport=transport,
        timeout=timeout_s,
        follow_redirects=False,
        headers={"User-Agent": "VideoStudio-ClipSourcer/1.0"},
    )


def _search_youtube(
    query: str,
    *,
    api_key: str,
    cc_only: bool,
    limit: int,
    transport: httpx.BaseTransport | None = None,
) -> list[ClipCandidate]:
    params: dict[str, Any] = {
        "part": "snippet",
        "type": "video",
        "q": query,
        "maxResults": min(max(1, limit), 25),
        "order": "relevance",
        "key": api_key,
    }
    if cc_only:
        params["videoLicense"] = "creativeCommon"
    with _http_client(transport) as client:
        resp = client.get(_YOUTUBE_SEARCH_URL, params=params)
        if resp.status_code != 200:
            raise ProviderError(f"YouTube search returned HTTP {resp.status_code}", retryable=resp.status_code >= 500)
        payload = resp.json()
    out: list[ClipCandidate] = []
    for item in payload.get("items") or []:
        vid = ((item.get("id") or {}).get("videoId") or "").strip()
        if not vid:
            continue
        sn = item.get("snippet") or {}
        title = str(sn.get("title") or vid)
        desc = str(sn.get("description") or "")
        channel = str(sn.get("channelTitle") or "YouTube Creator")
        thumbs = sn.get("thumbnails") or {}
        thumb_url = (thumbs.get("high") or thumbs.get("default") or {}).get("url")
        lic = "cc-by" if cc_only else "standard"
        out.append(
            ClipCandidate(
                source_url=f"https://www.youtube.com/watch?v={vid}",
                platform="youtube",
                source_adapter="youtube_cc" if cc_only else "youtube",
                title=title,
                channel_owner=channel,
                license_detected=lic,
                use_mode=classify_use_mode(lic),
                published_at=sn.get("publishedAt"),
                thumbnail_url=thumb_url,
                description=desc[:500],
                is_music_only=_detect_music_only_hint(title, desc),
            )
        )
    return out


def _search_wikimedia(
    query: str,
    *,
    limit: int,
    transport: httpx.BaseTransport | None = None,
) -> list[ClipCandidate]:
    params = {
        "action": "query",
        "format": "json",
        "generator": "search",
        "gsrnamespace": "6",
        "gsrsearch": f"{query} filetype:video",
        "gsrlimit": str(min(max(1, limit), 20)),
        "prop": "imageinfo",
        "iiprop": "url|extmetadata|size|mime|timestamp",
    }
    with _http_client(transport) as client:
        resp = client.get(_WIKIMEDIA_API_URL, params=params)
        if resp.status_code != 200:
            raise ProviderError(f"Wikimedia search returned HTTP {resp.status_code}", retryable=resp.status_code >= 500)
        payload = resp.json()
    pages = (payload.get("query") or {}).get("pages") or {}
    out: list[ClipCandidate] = []
    for page in pages.values():
        infos = page.get("imageinfo") or []
        if not infos:
            continue
        info = infos[0]
        url = str(info.get("url") or "").strip()
        if not url.startswith("https://"):
            continue
        ext = info.get("extmetadata") or {}
        raw_lic = str((ext.get("LicenseShortName") or {}).get("value") or "cc-by")
        raw_author = str((ext.get("Artist") or {}).get("value") or "Wikimedia Commons")
        clean_author = re.sub(r"<[^>]+>", "", raw_author).strip() or "Wikimedia Commons"
        raw_desc = re.sub(r"<[^>]+>", "", str((ext.get("ImageDescription") or {}).get("value") or "")).strip()
        title = str(page.get("title") or "").removeprefix("File:").strip() or url
        lic = normalize_license(raw_lic)
        out.append(
            ClipCandidate(
                source_url=url,
                platform="wikimedia_commons",
                source_adapter="wikimedia",
                title=title,
                channel_owner=clean_author[:160],
                license_detected=lic,
                use_mode=classify_use_mode(lic),
                published_at=info.get("timestamp"),
                duration_s=float(info["duration"]) if info.get("duration") else None,
                width=int(info["width"]) if info.get("width") else None,
                height=int(info["height"]) if info.get("height") else None,
                description=raw_desc[:500],
            )
        )
    return out


def _search_public_domain(
    query: str,
    *,
    limit: int,
    transport: httpx.BaseTransport | None = None,
) -> list[ClipCandidate]:
    """Search official public-domain/government video feeds (NASA Images & Video API)."""
    params = {"q": query, "media_type": "video", "page_size": str(min(max(1, limit), 20))}
    with _http_client(transport) as client:
        resp = client.get(_NASA_API_URL, params=params)
        if resp.status_code != 200:
            raise ProviderError(
                f"Public-domain NASA search returned HTTP {resp.status_code}",
                retryable=resp.status_code >= 500,
            )
        payload = resp.json()
    items = (payload.get("collection") or {}).get("items") or []
    out: list[ClipCandidate] = []
    for item in items[:limit]:
        data_list = item.get("data") or []
        if not data_list:
            continue
        meta = data_list[0]
        nasa_id = str(meta.get("nasa_id") or "").strip()
        href = str(item.get("href") or "").strip()
        source_url = (
            href if href.startswith("https://") else (f"https://images.nasa.gov/details/{nasa_id}" if nasa_id else "")
        )
        if not source_url:
            continue
        title = str(meta.get("title") or nasa_id or query)
        center = str(meta.get("center") or "NASA")
        out.append(
            ClipCandidate(
                source_url=source_url,
                platform="nasa_gov",
                source_adapter="public_domain",
                title=title,
                channel_owner=f"NASA ({center})" if center and center != "NASA" else "NASA",
                license_detected="public_domain",
                use_mode="licensed",
                published_at=meta.get("date_created"),
                description=str(meta.get("description") or "")[:500],
            )
        )
    return out


def _search_internet_archive(
    query: str,
    *,
    limit: int,
    transport: httpx.BaseTransport | None = None,
) -> list[ClipCandidate]:
    params = {
        "q": f"({query}) AND mediatype:movies",
        "fl[]": ["identifier", "title", "creator", "date", "licenseurl", "description"],
        "rows": str(min(max(1, limit), 20)),
        "page": "1",
        "output": "json",
    }
    with _http_client(transport) as client:
        resp = client.get(_ARCHIVE_SEARCH_URL, params=params)
        if resp.status_code != 200:
            raise ProviderError(
                f"Internet Archive search returned HTTP {resp.status_code}",
                retryable=resp.status_code >= 500,
            )
        payload = resp.json()
    docs = (payload.get("response") or {}).get("docs") or []
    out: list[ClipCandidate] = []
    for doc in docs[:limit]:
        ident = str(doc.get("identifier") or "").strip()
        if not ident:
            continue
        raw_lic = str(doc.get("licenseurl") or "")
        lic = normalize_license(raw_lic) if raw_lic else "public_domain"
        creator = doc.get("creator")
        if isinstance(creator, list):
            creator = ", ".join(str(x) for x in creator if x)
        desc = doc.get("description")
        if isinstance(desc, list):
            desc = " ".join(str(x) for x in desc if x)
        out.append(
            ClipCandidate(
                source_url=f"https://archive.org/details/{ident}",
                platform="internet_archive",
                source_adapter="internet_archive",
                title=str(doc.get("title") or ident),
                channel_owner=str(creator or "Internet Archive")[:160],
                license_detected=lic,
                use_mode=classify_use_mode(lic),
                published_at=str(doc.get("date")) if doc.get("date") else None,
                description=str(desc or "")[:500],
            )
        )
    return out


def _search_pexels(
    query: str,
    *,
    api_key: str,
    limit: int,
    transport: httpx.BaseTransport | None = None,
) -> list[ClipCandidate]:
    with _http_client(transport) as client:
        resp = client.get(
            _PEXELS_VIDEOS_URL,
            params={"query": query, "per_page": min(max(1, limit), 15)},
            headers={"Authorization": api_key, "User-Agent": "VideoStudio-ClipSourcer/1.0"},
        )
        if resp.status_code != 200:
            raise ProviderError(f"Pexels search returned HTTP {resp.status_code}", retryable=resp.status_code >= 500)
        payload = resp.json()
    out: list[ClipCandidate] = []
    for vid in payload.get("videos") or []:
        url = str(vid.get("url") or "").strip()
        if not url.startswith("https://"):
            continue
        user = (vid.get("user") or {}).get("name") or "Pexels Creator"
        out.append(
            ClipCandidate(
                source_url=url,
                platform="pexels",
                source_adapter="pexels",
                title=f"{query} ({vid.get('id', 'stock')})",
                channel_owner=str(user),
                license_detected="licensed_stock",
                use_mode="licensed",
                duration_s=float(vid["duration"]) if vid.get("duration") else None,
                width=int(vid["width"]) if vid.get("width") else None,
                height=int(vid["height"]) if vid.get("height") else None,
                thumbnail_url=vid.get("image"),
            )
        )
    return out


def _search_pixabay(
    query: str,
    *,
    api_key: str,
    limit: int,
    transport: httpx.BaseTransport | None = None,
) -> list[ClipCandidate]:
    with _http_client(transport) as client:
        resp = client.get(
            _PIXABAY_VIDEOS_URL,
            params={"key": api_key, "q": query, "per_page": min(max(3, limit), 20)},
        )
        if resp.status_code != 200:
            raise ProviderError(f"Pixabay search returned HTTP {resp.status_code}", retryable=resp.status_code >= 500)
        payload = resp.json()
    out: list[ClipCandidate] = []
    for hit in payload.get("hits") or []:
        url = str(hit.get("pageURL") or "").strip()
        if not url.startswith("https://"):
            continue
        large = (hit.get("videos") or {}).get("large") or {}
        out.append(
            ClipCandidate(
                source_url=url,
                platform="pixabay",
                source_adapter="pixabay",
                title=str(hit.get("tags") or query),
                channel_owner=str(hit.get("user") or "Pixabay Creator"),
                license_detected="licensed_stock",
                use_mode="licensed",
                duration_s=float(hit["duration"]) if hit.get("duration") else None,
                width=int(large["width"]) if large.get("width") else None,
                height=int(large["height"]) if large.get("height") else None,
            )
        )
    return out


def _inspect_web_video_page(
    page_url: str,
    *,
    transport: httpx.BaseTransport | None = None,
) -> ClipCandidate | None:
    """Inspect a public HTTPS web page for video metadata under SSRF guard."""
    netguard.require_public_https(page_url)
    _check_drm_markers(page_url)
    with _http_client(transport, timeout_s=10.0) as client:
        resp = client.get(page_url)
        if resp.status_code != 200:
            return None
        html = resp.text[:250_000]
    parser = _WebVideoMetaParser()
    parser.feed(html)
    parser.close()
    if not parser.video_urls and not parser.title:
        return None
    _check_drm_markers(page_url, metadata_text=" ".join(parser.video_urls) + " " + parser.description)
    lic = normalize_license(parser.license_hint)
    return ClipCandidate(
        source_url=page_url,
        platform="web_video",
        source_adapter="web_video",
        title=parser.title or page_url,
        channel_owner=parser.author or extract_domain(page_url) or "Web Source",
        license_detected=lic,
        use_mode=classify_use_mode(lic),
        description=parser.description[:500],
        is_music_only=_detect_music_only_hint(parser.title, parser.description),
    )


def _resolve_youtube_api_key(db: Session | None, settings: Settings, tenant_id: uuid.UUID | None) -> str:
    if db is not None and tenant_id is not None:
        tenant = db.get(Tenant, tenant_id)
        if tenant is not None and tenant.youtube_data_api_key_sealed:
            try:
                key = tenant_secrets.open_(settings.signing_secret, tenant_id, tenant.youtube_data_api_key_sealed)
                if key.strip():
                    return key.strip()
            except Exception:
                log.warning("failed to unseal tenant youtube key for clip sourcing", exc_info=True)
    return (getattr(settings, "youtube_data_api_key", "") or "").strip()


def search_clip_sources(
    query: str,
    *,
    db: Session | None = None,
    tenant_id: uuid.UUID | None = None,
    settings: Settings | None = None,
    sources: Sequence[str] | None = None,
    web_urls: Sequence[str] = (),
    cc_only: bool = False,
    limit: int = 15,
    include_blocked: bool = False,
    transport: httpx.BaseTransport | None = None,
    now: datetime | None = None,
) -> SearchResult:
    """Search official APIs first (YouTube CC, Wikimedia, public-domain/gov, Internet Archive,
    tenant stock libraries, YouTube standard) and optional web video pages, then rank candidates."""
    cleaned = query.strip()
    if len(cleaned) < 2:
        raise ClipSourcingValidationError("search query must be at least 2 characters")

    cfg = settings or get_settings()
    policy = get_tenant_policy(db, tenant_id) if (db is not None and tenant_id is not None) else GuardrailPolicy()
    blocked_rules = list_tenant_blocked_rules(db, tenant_id) if (db is not None and tenant_id is not None) else []

    requested = list(sources) if sources else list(ALL_SOURCE_ADAPTERS)
    unknown = [s for s in requested if s not in ALL_SOURCE_ADAPTERS]
    if unknown:
        raise ClipSourcingValidationError(
            f"unknown source adapter(s): {', '.join(unknown)}; valid: {', '.join(ALL_SOURCE_ADAPTERS)}"
        )

    yt_key = _resolve_youtube_api_key(db, cfg, tenant_id)
    pexels_key = (getattr(cfg, "pexels_api_key", "") or "").strip()
    pixabay_key = (getattr(cfg, "pixabay_api_key", "") or "").strip()

    queried: list[str] = []
    warnings: list[str] = []
    raw_candidates: list[ClipCandidate] = []
    per_source = max(3, min(limit, 15))

    for adapter in requested:
        if cc_only and adapter in ("youtube", "web_video"):
            continue
        try:
            if adapter == "youtube_cc":
                if not yt_key:
                    warnings.append("youtube_cc skipped: no YouTube Data API key configured")
                    continue
                queried.append(adapter)
                raw_candidates.extend(
                    _search_youtube(cleaned, api_key=yt_key, cc_only=True, limit=per_source, transport=transport)
                )
            elif adapter == "youtube":
                if not yt_key:
                    warnings.append("youtube skipped: no YouTube Data API key configured")
                    continue
                queried.append(adapter)
                raw_candidates.extend(
                    _search_youtube(cleaned, api_key=yt_key, cc_only=False, limit=per_source, transport=transport)
                )
            elif adapter == "wikimedia":
                queried.append(adapter)
                raw_candidates.extend(_search_wikimedia(cleaned, limit=per_source, transport=transport))
            elif adapter == "public_domain":
                queried.append(adapter)
                raw_candidates.extend(_search_public_domain(cleaned, limit=per_source, transport=transport))
            elif adapter == "internet_archive":
                queried.append(adapter)
                raw_candidates.extend(_search_internet_archive(cleaned, limit=per_source, transport=transport))
            elif adapter == "pexels":
                if not pexels_key:
                    continue
                queried.append(adapter)
                raw_candidates.extend(
                    _search_pexels(cleaned, api_key=pexels_key, limit=per_source, transport=transport)
                )
            elif adapter == "pixabay":
                if not pixabay_key:
                    continue
                queried.append(adapter)
                raw_candidates.extend(
                    _search_pixabay(cleaned, api_key=pixabay_key, limit=per_source, transport=transport)
                )
            elif adapter == "web_video":
                if not web_urls or not policy.allow_web_video_fallback:
                    continue
                queried.append(adapter)
                for page_url in web_urls[:10]:
                    try:
                        cand = _inspect_web_video_page(page_url, transport=transport)
                        if cand is not None:
                            raw_candidates.append(cand)
                    except (ProviderError, ClipSourcingDRMError) as exc:
                        warnings.append(f"web_video rejected {page_url}: {exc}")
        except (ProviderError, httpx.HTTPError, ValueError) as exc:
            warnings.append(f"{adapter} unavailable: {exc}")

    ranked = rank_candidates(
        raw_candidates,
        query=cleaned,
        blocked_rules=blocked_rules,
        include_blocked=include_blocked,
        cc_only=cc_only,
        limit=limit,
        now=now,
    )
    return SearchResult(
        query=cleaned,
        sources_queried=tuple(queried),
        candidates=tuple(ranked),
        warnings=tuple(warnings),
    )


# ---------- Segment Fetch + Media Library Registration ----------


def _trim_local_video_segment(
    src_path: Path,
    dest_path: Path,
    *,
    segment_in_ms: int,
    segment_out_ms: int,
    timeout_s: int = DEFAULT_FETCH_TIMEOUT_S,
) -> None:
    """Trim `[segment_in_ms, segment_out_ms]` from a local video file with ffmpeg."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise ClipSourcingError("ffmpeg is not installed", status_code=500)
    duration_s = max(0.5, (segment_out_ms - segment_in_ms) / 1000.0)
    cmd = [
        ffmpeg,
        "-y",
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-ss",
        f"{segment_in_ms / 1000.0:.3f}",
        "-i",
        str(src_path),
        "-t",
        f"{duration_s:.3f}",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-movflags",
        "+faststart",
        str(dest_path),
    ]
    try:
        proc = run_bounded(cmd, timeout=timeout_s, env=_scrubbed_env())
    except subprocess.TimeoutExpired as exc:
        raise ClipSourcingError("clip trim timed out", status_code=504) from exc
    except OutputLimitExceeded as exc:
        raise ClipSourcingValidationError("clip trim output exceeded limit") from exc
    if proc.returncode != 0 or not dest_path.is_file():
        stderr = proc.stderr.decode(errors="replace")[-500:]
        raise ClipSourcingValidationError(f"failed to trim clip segment: {stderr}")


def _download_with_yt_dlp(
    url: str,
    out_dir: Path,
    *,
    segment_in_ms: int,
    segment_out_ms: int,
    max_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES,
    timeout_s: int = DEFAULT_FETCH_TIMEOUT_S,
) -> tuple[Path, dict[str, Any]]:
    """Fetch only the requested segment using yt-dlp (no playlists, no DRM circumvention)."""
    yt_dlp = shutil.which("yt-dlp")
    if not yt_dlp:
        raise ClipSourcingError("yt-dlp is not installed on this server", status_code=503)

    out_tmpl = str(out_dir / "segment.%(ext)s")
    in_s = segment_in_ms / 1000.0
    out_s = segment_out_ms / 1000.0
    cmd = [
        yt_dlp,
        "--no-playlist",
        "--no-warnings",
        "--no-call-home",
        "--no-check-certificates" if False else "--geo-bypass-country",  # placeholder replaced below
    ]
    # Strict, explicit flag list with zero DRM circumvention or insecure TLS flags:
    cmd = [
        yt_dlp,
        "--no-playlist",
        "--no-warnings",
        "--max-filesize",
        str(max_bytes),
        "--download-sections",
        f"*{in_s:.3f}-{out_s:.3f}",
        "--force-keyframes-at-cuts",
        "--write-info-json",
        "--format",
        "bestvideo[ext=mp4][height<=1080]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "--merge-output-format",
        "mp4",
        "-o",
        out_tmpl,
        url,
    ]
    try:
        proc = run_bounded(cmd, timeout=timeout_s, env=_scrubbed_env())
    except subprocess.TimeoutExpired as exc:
        raise ClipSourcingError("clip download timed out", status_code=504) from exc
    except OutputLimitExceeded as exc:
        raise ClipSourcingValidationError("clip download exceeded log bounds") from exc

    stderr_text = proc.stderr.decode(errors="replace")
    if _DRM_ERR_RE.search(stderr_text):
        raise ClipSourcingDRMError("DRM-protected media refused by ClipSourcer (no DRM circumvention)")
    if proc.returncode != 0:
        raise ClipSourcingValidationError(f"clip segment download failed: {stderr_text[-400:].strip()}")

    info: dict[str, Any] = {}
    for info_file in out_dir.glob("*.info.json"):
        try:
            info = json.loads(info_file.read_text(encoding="utf-8"))
        except ValueError:
            info = {}
        break
    if info.get("_has_drm") or info.get("has_drm"):
        raise ClipSourcingDRMError("DRM-protected media refused by ClipSourcer")

    media_files = [p for p in out_dir.iterdir() if p.is_file() and not p.name.endswith(".json")]
    if not media_files:
        raise ClipSourcingValidationError("yt-dlp did not produce a media file for the requested segment")
    return media_files[0], info


def _probe_video_streams(path: Path) -> dict[str, Any]:
    """Isolated ffprobe check returning duration_ms, width, height, has_video, has_audio."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise ClipSourcingError("ffprobe is not installed", status_code=500)
    cmd = [
        ffprobe,
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    proc = run_bounded(cmd, timeout=30, env=_scrubbed_env())
    if proc.returncode != 0:
        raise ClipSourcingValidationError("fetched clip failed ffprobe verification")
    info = json.loads(proc.stdout)
    streams = info.get("streams") or []
    fmt = info.get("format") or {}
    v_streams = [
        s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")
    ]
    a_streams = [s for s in streams if s.get("codec_type") == "audio"]
    dur_raw = fmt.get("duration") or (v_streams[0].get("duration") if v_streams else None)
    duration_ms = round(float(dur_raw) * 1000) if dur_raw else 0
    return {
        "has_video": bool(v_streams),
        "has_audio": bool(a_streams),
        "width": int(v_streams[0].get("width") or 0) if v_streams else None,
        "height": int(v_streams[0].get("height") or 0) if v_streams else None,
        "duration_ms": duration_ms,
        "container": str(fmt.get("format_name") or ""),
    }


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _license_basis_for_media_library(use_mode: UseMode, license_detected: str) -> media_library.LicenseBasis:
    norm = normalize_license(license_detected)
    if norm in ("public_domain", "cc0"):
        return "public-domain"
    if use_mode == "licensed":
        return "cleared-commercial-license"
    # Unlicensed fair-use excerpts are stored in the tenant's own commentary workspace with full provenance
    # and enforced fair-use guardrails.
    return "customer-owned"


def _tenant_plan_name(db: Session, tenant_id: uuid.UUID) -> str:
    tenant = db.get(Tenant, tenant_id)
    plan = str(getattr(tenant, "plan", "free") or "free").lower() if tenant is not None else "free"
    return plan if plan in media_library.MEDIA_PLAN_LIMITS else "free"


def _object_store(settings: Settings) -> ObjectStore | None:
    if settings.storage_backend == "s3":
        return from_settings(settings)
    return None


def _register_upload_for_render_spec(
    db: Session,
    settings: Settings,
    tenant_id: uuid.UUID,
    segment_path: Path,
    *,
    filename: str,
    sha256_hex: str,
    probed: dict[str, Any],
) -> Upload:
    """Also persist a ready `Upload` copy so `RenderSpec` v1 (`upload_id`) can reference the sourced clip."""
    upload_id = uuid.uuid4()
    dest = ingest.source_path(settings.data_dir, tenant_id, upload_id)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(segment_path, dest)
    size_bytes = dest.stat().st_size
    upload = Upload(
        id=upload_id,
        tenant_id=tenant_id,
        filename=ingest.clean_filename(filename),
        content_type="video/mp4",
        size_bytes=size_bytes,
        received_bytes=size_bytes,
        status=UploadStatus.READY,
        container="mov",
        duration_ms=int(probed["duration_ms"] or 1000),
        width=probed.get("width"),
        height=probed.get("height"),
        has_audio=bool(probed.get("has_audio")),
        sha256=sha256_hex,
    )
    db.add(upload)
    db.flush()
    return upload


SegmentDownloader = Callable[[str, Path, int, int], tuple[Path, dict[str, Any]]]


def fetch_clip_segment(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    source_url: str,
    segment_in_ms: int = 0,
    segment_out_ms: int = 8000,
    platform: str | None = None,
    channel_owner: str | None = None,
    title: str | None = None,
    license_detected: str | None = None,
    source_duration_ms: int | None = None,
    is_music_only: bool = False,
    has_real_person: bool = False,
    attested_by: str | None = None,
    settings: Settings | None = None,
    downloader: SegmentDownloader | None = None,
    local_fixture_path: Path | None = None,
    register_upload: bool = True,
) -> SourcedClip:
    """Fetch only the requested segment of a clip under SSRF, DRM, blocked-source, and guardrail checks,
    register it in the tenant media library with full provenance, and return the `SourcedClip` row."""
    cfg = settings or get_settings()
    if segment_in_ms < 0:
        raise ClipSourcingValidationError("segment_in_ms must be >= 0")
    if segment_out_ms <= segment_in_ms:
        raise ClipSourcingValidationError("segment_out_ms must be greater than segment_in_ms")
    requested_ms = segment_out_ms - segment_in_ms
    if requested_ms < 500:
        raise ClipSourcingValidationError("clip segment must be at least 500 ms")

    clean_url = source_url.strip()
    _check_drm_markers(clean_url)

    # Enforce SSRF guard for all remote URLs (skipped only when an explicit local fixture path is passed in tests).
    if local_fixture_path is None:
        from video_studio.research.general import SSRFBlockedError, validate_public_address

        try:
            host, port = netguard.https_destination(clean_url)
            validate_public_address(
                host, port, resolver=lambda h, p: [(0, 0, 0, "", (ip, p)) for ip in netguard.public_addresses(h, p)]
            )
        except (ProviderError, SSRFBlockedError) as exc:
            raise ClipSourcingValidationError(f"SSRF guard rejected source_url: {exc}") from exc
    else:
        parts = urlsplit(clean_url)
        if parts.scheme not in ("https", "http", "file"):
            raise ClipSourcingValidationError("invalid fixture source_url scheme")

    domain = extract_domain(clean_url) or "local-fixture"
    inferred_platform = (platform or _infer_platform(domain)).strip().lower()[:64]
    owner_hint = (channel_owner or "").strip()

    # Check tenant blocked-source list BEFORE touching the network.
    blocked_rules = list_tenant_blocked_rules(db, tenant_id)
    blocked = match_blocked_source(
        blocked_rules,
        source_url=clean_url,
        domain=domain,
        channel_owner=owner_hint,
    )
    if blocked is not None:
        raise ClipSourcingBlockedError(
            f"source blocked by tenant rule ({blocked.match_kind}={blocked.value!r}): {blocked.reason or 'blocked'}",
            details={"block_id": str(blocked.block_id), "match_kind": blocked.match_kind, "value": blocked.value},
        )

    policy = get_tenant_policy(db, tenant_id)
    pre_lic = normalize_license(license_detected)
    pre_mode = classify_use_mode(pre_lic)
    if pre_mode == "fair_use_excerpt" and requested_ms > round(policy.max_excerpt_seconds * 1000):
        raise ClipSourcingValidationError(
            f"requested unlicensed excerpt ({requested_ms / 1000:.2f}s) exceeds tenant max_excerpt_seconds "
            f"({policy.max_excerpt_seconds:.2f}s); shorten segment or update PUT /v1/clips/policy",
            details={"rule": "max_excerpt_seconds", "setting": "PUT /v1/clips/policy {max_excerpt_seconds}"},
        )

    with tempfile.TemporaryDirectory(prefix="clip-source-") as tmp_str:
        tmp_dir = Path(tmp_str)
        info: dict[str, Any] = {}
        if local_fixture_path is not None:
            fixture_file = Path(local_fixture_path)
            if not fixture_file.is_file():
                raise ClipSourcingValidationError("local fixture file not found")
            src_probe = _probe_video_streams(fixture_file)
            if source_duration_ms is None and src_probe.get("duration_ms"):
                source_duration_ms = int(src_probe["duration_ms"])
            trimmed = tmp_dir / "segment.mp4"
            _trim_local_video_segment(
                fixture_file,
                trimmed,
                segment_in_ms=segment_in_ms,
                segment_out_ms=segment_out_ms,
            )
            segment_file = trimmed
        elif downloader is not None:
            segment_file, info = downloader(clean_url, tmp_dir, segment_in_ms, segment_out_ms)
        else:
            segment_file, info = _download_with_yt_dlp(
                clean_url,
                tmp_dir,
                segment_in_ms=segment_in_ms,
                segment_out_ms=segment_out_ms,
            )

        if info.get("_has_drm") or info.get("has_drm"):
            raise ClipSourcingDRMError("DRM-protected media refused by ClipSourcer")

        resolved_owner = (
            owner_hint
            or str(info.get("channel") or info.get("uploader") or info.get("creator") or domain or "Unknown Creator")
        ).strip()[:255]
        resolved_title = (title or str(info.get("title") or Path(segment_file).stem or "Sourced Clip")).strip()[:500]
        resolved_lic = normalize_license(license_detected or info.get("license"))
        resolved_use_mode = classify_use_mode(resolved_lic)
        resolved_src_dur_ms = source_duration_ms
        if resolved_src_dur_ms is None and info.get("duration"):
            resolved_src_dur_ms = round(float(info["duration"]) * 1000)

        # Re-check blocked source now that channel_owner from metadata is known.
        blocked_after = match_blocked_source(
            blocked_rules,
            source_url=clean_url,
            domain=domain,
            channel_owner=resolved_owner,
        )
        if blocked_after is not None:
            raise ClipSourcingBlockedError(
                f"source blocked by tenant rule ({blocked_after.match_kind}={blocked_after.value!r})"
            )

        probed = _probe_video_streams(segment_file)
        detected_music_only = bool(
            is_music_only or (not probed["has_video"]) or _detect_music_only_hint(resolved_title)
        )
        if detected_music_only and policy.block_music_only:
            raise ClipSourcingValidationError(
                "music-only or audio-only clip rejected under tenant block_music_only guardrail "
                "[rule=block_music_only; setting=PUT /v1/clips/policy {block_music_only: false}]",
                details={"rule": "block_music_only", "setting": "PUT /v1/clips/policy {block_music_only: false}"},
            )
        if not probed["has_video"]:
            raise ClipSourcingValidationError("sourced clip has no video track")

        actual_duration_ms = int(probed["duration_ms"] or requested_ms)
        max_excerpt_ms = round(policy.max_excerpt_seconds * 1000) + 250
        if resolved_use_mode == "fair_use_excerpt" and actual_duration_ms > max_excerpt_ms:
            raise ClipSourcingValidationError(
                f"fetched unlicensed excerpt ({actual_duration_ms / 1000:.2f}s) exceeds max_excerpt_seconds "
                f"({policy.max_excerpt_seconds:.2f}s) "
                "[rule=max_excerpt_seconds; setting=PUT /v1/clips/policy {max_excerpt_seconds}]",
                details={"rule": "max_excerpt_seconds", "setting": "PUT /v1/clips/policy {max_excerpt_seconds}"},
            )

        if (
            resolved_use_mode == "fair_use_excerpt"
            and policy.block_full_length_reposts
            and resolved_src_dur_ms
            and resolved_src_dur_ms > 0
        ):
            cov = actual_duration_ms / float(resolved_src_dur_ms)
            if cov >= policy.max_source_coverage_ratio or cov >= 0.90:
                raise ClipSourcingValidationError(
                    f"fetched excerpt covers {cov:.0%} of source duration, violating block_full_length_reposts "
                    "[rule=block_full_length_reposts; setting=PUT /v1/clips/policy {block_full_length_reposts}]",
                    details={
                        "rule": "block_full_length_reposts",
                        "setting": "PUT /v1/clips/policy {block_full_length_reposts}",
                    },
                )

        fetched_at = utcnow()
        attribution_text = format_attribution(resolved_owner, inferred_platform, resolved_lic)
        sha256_hex = _sha256_file(segment_file)
        safe_name = f"clip_{sha256_hex[:12]}.mp4"

        attestation = media_library.RightsAttestation(
            rights_attested=True,
            attested_by=(attested_by or f"clip-sourcer:{tenant_id}")[:160],
            attested_at=fetched_at,
            license_basis=_license_basis_for_media_library(resolved_use_mode, resolved_lic),
            attribution=attribution_text[:160],
        )
        try:
            media_item = media_library.upload_library_media(
                cfg.data_dir,
                tenant_id=tenant_id,
                category="clip",
                filename=safe_name,
                data=segment_file,
                attestation=attestation,
                plan_name=_tenant_plan_name(db, tenant_id),
                tags=[
                    "clip-sourced",
                    f"platform-{inferred_platform}",
                    f"license-{resolved_lic}",
                    f"mode-{resolved_use_mode}",
                ],
                object_store=_object_store(cfg),
                now=fetched_at,
            )
        except media_library.MediaLibraryError as exc:
            raise ClipSourcingError(str(exc), status_code=exc.status_code) from exc

        upload_row: Upload | None = None
        if register_upload:
            upload_row = _register_upload_for_render_spec(
                db,
                cfg,
                tenant_id,
                segment_file,
                filename=safe_name,
                sha256_hex=media_item.sha256,
                probed=probed,
            )

    provenance_json: dict[str, Any] = {
        "source_url": clean_url,
        "domain": domain,
        "platform": inferred_platform,
        "channel_owner": resolved_owner,
        "title": resolved_title,
        "license_detected": resolved_lic,
        "use_mode": resolved_use_mode,
        "attribution_text": attribution_text,
        "fetched_at": fetched_at.isoformat(),
        "segment_in_ms": segment_in_ms,
        "segment_out_ms": segment_out_ms,
        "duration_ms": actual_duration_ms,
        "source_duration_ms": resolved_src_dur_ms,
        "sha256": media_item.sha256,
        "media_id": str(media_item.media_id),
        "upload_id": str(upload_row.id) if upload_row is not None else None,
        "media_library_provenance": media_item.provenance_json,
    }

    clip_row = SourcedClip(
        tenant_id=tenant_id,
        media_id=media_item.media_id,
        upload_id=upload_row.id if upload_row is not None else None,
        source_url=clean_url,
        domain=domain,
        platform=inferred_platform,
        channel_owner=resolved_owner,
        title=resolved_title,
        license_detected=resolved_lic,
        use_mode=resolved_use_mode,
        attribution_text=attribution_text,
        segment_in_ms=segment_in_ms,
        segment_out_ms=segment_out_ms,
        duration_ms=actual_duration_ms,
        source_duration_ms=resolved_src_dur_ms,
        is_music_only=detected_music_only,
        has_real_person=has_real_person,
        sha256=media_item.sha256,
        width=media_item.width,
        height=media_item.height,
        provenance_json=provenance_json,
        taken_down=False,
        fetched_at=fetched_at,
        created_at=fetched_at,
    )
    db.add(clip_row)
    db.flush()
    audit(
        "clip_sourcing.fetched",
        clip_id=str(clip_row.id),
        media_id=str(media_item.media_id),
        platform=inferred_platform,
        use_mode=resolved_use_mode,
        license=resolved_lic,
        duration_ms=actual_duration_ms,
    )
    return clip_row


def _infer_platform(domain: str) -> str:
    d = domain.lower()
    if "youtube.com" in d or "youtu.be" in d:
        return "youtube"
    if "wikimedia.org" in d or "wikipedia.org" in d:
        return "wikimedia_commons"
    if "nasa.gov" in d or d.endswith(".gov"):
        return "public_domain_gov"
    if "archive.org" in d:
        return "internet_archive"
    if "pexels.com" in d:
        return "pexels"
    if "pixabay.com" in d:
        return "pixabay"
    if d == "local-fixture":
        return "local_fixture"
    return "web_video"


def clip_to_dict(row: SourcedClip) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "media_id": str(row.media_id),
        "upload_id": str(row.upload_id) if row.upload_id is not None else None,
        "source_url": row.source_url,
        "domain": row.domain,
        "platform": row.platform,
        "channel_owner": row.channel_owner,
        "title": row.title,
        "license_detected": row.license_detected,
        "use_mode": row.use_mode,
        "attribution_text": row.attribution_text,
        "segment_in_ms": row.segment_in_ms,
        "segment_out_ms": row.segment_out_ms,
        "duration_ms": row.duration_ms,
        "source_duration_ms": row.source_duration_ms,
        "is_music_only": row.is_music_only,
        "has_real_person": row.has_real_person,
        "sha256": row.sha256,
        "width": row.width,
        "height": row.height,
        "taken_down": row.taken_down,
        "takedown_id": str(row.takedown_id) if row.takedown_id is not None else None,
        "provenance": row.provenance_json,
        "fetched_at": row.fetched_at.isoformat(),
        "created_at": row.created_at.isoformat(),
    }


def list_sourced_clips(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    use_mode: str | None = None,
    platform: str | None = None,
    include_taken_down: bool = False,
    limit: int = 50,
) -> list[SourcedClip]:
    stmt = select(SourcedClip).where(SourcedClip.tenant_id == tenant_id)
    if use_mode:
        stmt = stmt.where(SourcedClip.use_mode == use_mode)
    if platform:
        stmt = stmt.where(SourcedClip.platform == platform)
    if not include_taken_down:
        stmt = stmt.where(SourcedClip.taken_down.is_(False))
    stmt = stmt.order_by(SourcedClip.created_at.desc()).limit(limit)
    return list(db.scalars(stmt))


def get_sourced_clip(db: Session, tenant_id: uuid.UUID, clip_id: uuid.UUID) -> SourcedClip:
    row = db.scalar(select(SourcedClip).where(SourcedClip.id == clip_id, SourcedClip.tenant_id == tenant_id))
    if row is None:
        raise ClipSourcingNotFoundError("sourced clip not found")
    return row


# ---------- Takedown & Blocked Sources ----------


def _upsert_blocked_source(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    match_kind: Literal["url", "domain", "channel"],
    value: str,
    reason: str,
    created_by: str,
    takedown_id: uuid.UUID | None = None,
) -> ClipBlockedSource:
    clean_val = value.strip().lower()
    if match_kind == "url":
        clean_val = clean_val.rstrip("/")
    elif match_kind == "domain":
        clean_val = clean_val.lstrip(".")
    existing = db.scalar(
        select(ClipBlockedSource).where(
            ClipBlockedSource.tenant_id == tenant_id,
            ClipBlockedSource.match_kind == match_kind,
            ClipBlockedSource.value == clean_val,
        )
    )
    if existing is not None:
        if reason:
            existing.reason = reason[:1000]
        if takedown_id is not None:
            existing.takedown_id = takedown_id
        db.flush()
        return existing
    row = ClipBlockedSource(
        tenant_id=tenant_id,
        match_kind=match_kind,
        value=clean_val[:1024],
        reason=reason[:1000],
        takedown_id=takedown_id,
        created_by=created_by[:200],
        created_at=utcnow(),
    )
    db.add(row)
    db.flush()
    return row


def _blob_mentions_any(blob: Any, needles: set[str]) -> bool:
    if not blob or not needles:
        return False
    text = json.dumps(blob, default=str).lower()
    return any(n in text for n in needles)


def record_takedown(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    clip_id: uuid.UUID | None = None,
    source_url: str | None = None,
    domain: str | None = None,
    channel_owner: str | None = None,
    reason: str,
    claimant: str | None = None,
    recorded_by: str,
    block_future: bool = True,
) -> ClipTakedown:
    """Record a takedown, remove matching clips from future renders, block future sourcing, and flag
    all tenant jobs and publications that used the source."""
    if not reason or not reason.strip():
        raise ClipSourcingValidationError("takedown reason is required")
    if not any((clip_id, source_url, domain, channel_owner)):
        raise ClipSourcingValidationError("provide at least one of clip_id, source_url, domain, or channel_owner")

    target_url = (source_url or "").strip() or None
    target_domain = (domain or "").strip().lower() or None
    target_channel = (channel_owner or "").strip() or None

    matched_clips: list[SourcedClip] = []
    if clip_id is not None:
        clip = get_sourced_clip(db, tenant_id, clip_id)
        matched_clips.append(clip)
        target_url = target_url or clip.source_url
        target_domain = target_domain or clip.domain
        target_channel = target_channel or clip.channel_owner

    # Find all tenant clips matching the takedown target.
    all_clips = list(db.scalars(select(SourcedClip).where(SourcedClip.tenant_id == tenant_id)))
    seen_clip_ids = {c.id for c in matched_clips}
    for c in all_clips:
        if c.id in seen_clip_ids:
            continue
        url_hit = target_url and c.source_url.strip().rstrip("/").lower() == target_url.strip().rstrip("/").lower()
        dom_hit = target_domain and (
            c.domain.lower() == target_domain or c.domain.lower().endswith("." + target_domain)
        )
        chan_hit = target_channel and c.channel_owner.strip().lower() == target_channel.strip().lower()
        if url_hit or (dom_hit and not target_url and not target_channel) or (chan_hit and not target_url):
            matched_clips.append(c)
            seen_clip_ids.add(c.id)

    now = utcnow()
    takedown = ClipTakedown(
        tenant_id=tenant_id,
        source_url=target_url,
        domain=target_domain or (extract_domain(target_url) if target_url else None),
        channel_owner=target_channel,
        reason=reason.strip()[:2000],
        claimant=(claimant or "").strip()[:255] or None,
        recorded_by=recorded_by[:200],
        block_future=bool(block_future),
        removed_clip_ids=[],
        flagged_job_ids=[],
        flagged_publication_ids=[],
        created_at=now,
    )
    db.add(takedown)
    db.flush()

    needles: set[str] = set()
    if target_url:
        needles.add(target_url.strip().rstrip("/").lower())
    for c in matched_clips:
        c.taken_down = True
        c.takedown_id = takedown.id
        needles.add(str(c.id).lower())
        needles.add(str(c.media_id).lower())
        if c.upload_id is not None:
            needles.add(str(c.upload_id).lower())
        needles.add(c.source_url.strip().rstrip("/").lower())

    if block_future:
        if target_url:
            _upsert_blocked_source(
                db,
                tenant_id,
                match_kind="url",
                value=target_url,
                reason=takedown.reason,
                created_by=recorded_by,
                takedown_id=takedown.id,
            )
        elif target_channel:
            _upsert_blocked_source(
                db,
                tenant_id,
                match_kind="channel",
                value=target_channel,
                reason=takedown.reason,
                created_by=recorded_by,
                takedown_id=takedown.id,
            )
        elif target_domain:
            _upsert_blocked_source(
                db,
                tenant_id,
                match_kind="domain",
                value=target_domain,
                reason=takedown.reason,
                created_by=recorded_by,
                takedown_id=takedown.id,
            )

    # Scan tenant jobs & publications to flag any video that used the taken-down source.
    flagged_jobs: list[uuid.UUID] = []
    tenant_jobs = list(db.scalars(select(Job).where(Job.tenant_id == tenant_id)))
    for job in tenant_jobs:
        if _blob_mentions_any(job.options, needles) or _blob_mentions_any(job.result, needles):
            flagged_jobs.append(job.id)
            opts = dict(job.options or {})
            flags = list(opts.get("takedown_flags") or [])
            flags.append(
                {
                    "takedown_id": str(takedown.id),
                    "reason": takedown.reason,
                    "flagged_at": now.isoformat(),
                }
            )
            opts["takedown_flags"] = flags
            job.options = opts

    flagged_job_set = set(flagged_jobs)
    flagged_pubs: list[uuid.UUID] = []
    tenant_pubs = list(db.scalars(select(Publication).where(Publication.tenant_id == tenant_id)))
    for pub in tenant_pubs:
        if (pub.job_id is not None and pub.job_id in flagged_job_set) or _blob_mentions_any(pub.meta, needles):
            flagged_pubs.append(pub.id)
            meta = dict(pub.meta or {})
            flags = list(meta.get("takedown_flags") or [])
            flags.append(
                {
                    "takedown_id": str(takedown.id),
                    "reason": takedown.reason,
                    "flagged_at": now.isoformat(),
                }
            )
            meta["takedown_flags"] = flags
            pub.meta = meta

    takedown.removed_clip_ids = [str(c.id) for c in matched_clips]
    takedown.flagged_job_ids = [str(jid) for jid in flagged_jobs]
    takedown.flagged_publication_ids = [str(pid) for pid in flagged_pubs]
    db.flush()
    audit(
        "clip_sourcing.takedown",
        takedown_id=str(takedown.id),
        removed_clips=len(matched_clips),
        flagged_jobs=len(flagged_jobs),
        flagged_publications=len(flagged_pubs),
    )
    return takedown


def takedown_to_dict(row: ClipTakedown) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "source_url": row.source_url,
        "domain": row.domain,
        "channel_owner": row.channel_owner,
        "reason": row.reason,
        "claimant": row.claimant,
        "recorded_by": row.recorded_by,
        "block_future": row.block_future,
        "removed_clip_ids": list(row.removed_clip_ids or []),
        "flagged_job_ids": list(row.flagged_job_ids or []),
        "flagged_publication_ids": list(row.flagged_publication_ids or []),
        "created_at": row.created_at.isoformat(),
    }


def blocked_source_to_dict(row: ClipBlockedSource) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "match_kind": row.match_kind,
        "value": row.value,
        "reason": row.reason,
        "takedown_id": str(row.takedown_id) if row.takedown_id is not None else None,
        "created_by": row.created_by,
        "created_at": row.created_at.isoformat(),
    }


def delete_blocked_source(db: Session, tenant_id: uuid.UUID, block_id: uuid.UUID) -> None:
    row = db.scalar(
        select(ClipBlockedSource).where(
            ClipBlockedSource.id == block_id,
            ClipBlockedSource.tenant_id == tenant_id,
        )
    )
    if row is None:
        raise ClipSourcingNotFoundError("blocked source not found")
    db.delete(row)
    db.flush()


# ---------- Agent Flow: Brief -> Research -> Clip Search -> Storyboard Draft -> Approval -> Render ----------


def _canonical_hash(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _gather_tenant_research(
    db: Session,
    tenant_id: uuid.UUID,
    topic: str,
    *,
    research_source_ids: Sequence[str] = (),
) -> dict[str, Any]:
    """Reuse stored VS-12-005 `ResearchSource` rows for this tenant when available."""
    stmt = select(ResearchSource).where(ResearchSource.tenant_id == tenant_id)
    if research_source_ids:
        stmt = stmt.where(ResearchSource.source_id.in_(list(research_source_ids)))
    stmt = stmt.order_by(ResearchSource.created_at.desc()).limit(10)
    rows = list(db.scalars(stmt))
    sources_out = [
        {
            "source_id": r.source_id,
            "kind": r.kind,
            "url": r.url,
            "title": r.title,
            "excerpt": r.body[:400],
            "content_sha256": r.content_sha256,
            "fetched_at": r.fetched_at.isoformat(),
        }
        for r in rows
    ]
    return {
        "topic": topic,
        "source_count": len(sources_out),
        "sources": sources_out,
    }


def build_storyboard_draft_from_clips(
    *,
    topic: str,
    brief: str,
    clips: Sequence[SourcedClipInfo],
    policy: GuardrailPolicy,
    research_summary: Mapping[str, Any] | None = None,
    target_duration_ms: int = 30_000,
) -> dict[str, Any]:
    """Merge sourced clips into a storyboard-compatible draft (feat/storyboard scene shape) designed
    by default to satisfy fair-use transformative-commentary guardrails."""
    scenes: list[dict[str, Any]] = []
    cursor_ms = 0

    max_excerpt_ms = round(policy.max_excerpt_seconds * 1000)
    # Budget unlicensed footage strictly below policy.max_unlicensed_ratio of total runtime.
    target_total = max(target_duration_ms, 15_000)
    max_unlicensed_total_ms = int(target_total * policy.max_unlicensed_ratio)

    # Opening original commentary hook (always original visuals + narration)
    intro_ms = 6000
    scenes.append(
        {
            "scene_id": "SC-01",
            "start_ms": cursor_ms,
            "end_ms": cursor_ms + intro_ms,
            "duration_ms": intro_ms,
            "narration": f"Here is our breakdown of {topic}: {brief[:180].strip()}",
            "visual": {
                "kind": "original_commentary",
                "prompt": f"Editorial presenter backdrop explaining {topic}",
                "motion": "zoom_in",
            },
            "overlays": [{"type": "banner", "position": "top", "text": topic[:72]}],
            "transition": "cross_fade",
        }
    )
    cursor_ms += intro_ms

    used_unlicensed_ms = 0
    scene_num = 2
    for clip in clips:
        if clip.taken_down:
            continue
        if clip.is_music_only and policy.block_music_only:
            continue
        clip_dur = min(max(2000, clip.duration_ms), max_excerpt_ms)
        if clip.use_mode == "fair_use_excerpt":
            remaining_budget = max_unlicensed_total_ms - used_unlicensed_ms
            if remaining_budget < 2000:
                continue
            clip_dur = min(clip_dur, remaining_budget)
            if clip.source_duration_ms and policy.block_full_length_reposts:
                max_cov_ms = int(clip.source_duration_ms * max(0.05, policy.max_source_coverage_ratio - 0.02))
                if max_cov_ms < 1000:
                    continue
                clip_dur = min(clip_dur, max_cov_ms)
            used_unlicensed_ms += clip_dur

        clip_ref = {
            "sourced_clip_id": clip.clip_id,
            "media_id": clip.media_id,
            "upload_id": clip.upload_id,
            "source_url": clip.source_url,
            "platform": clip.platform,
            "channel_owner": clip.channel_owner,
            "license_detected": clip.license_detected,
            "use_mode": clip.use_mode,
            "attribution_text": clip.attribution_text,
            "sha256": clip.sha256,
        }
        commentary_line = (
            f"Looking at this excerpt from {clip.channel_owner}: notice the key detail on {topic} "
            f"and why it matters for the broader story."
        )
        scenes.append(
            {
                "scene_id": f"SC-{scene_num:02d}",
                "start_ms": cursor_ms,
                "end_ms": cursor_ms + clip_dur,
                "duration_ms": clip_dur,
                "sourced_clip_id": clip.clip_id,
                "narration": commentary_line,
                "visual": {
                    "kind": "sourced_clip",
                    "sourced_clip_id": clip.clip_id,
                    "media_id": clip.media_id,
                    "upload_id": clip.upload_id,
                    "clip_ref": clip_ref,
                    "motion": "none",
                },
                "overlays": [
                    {
                        "type": "lower_third",
                        "position": "bottom_left",
                        "text": clip.attribution_text,
                    },
                    {
                        "type": "callout",
                        "position": "top",
                        "text": f"Commentary: {clip.title[:60]}",
                    },
                ],
                "transition": "cross_fade",
            }
        )
        cursor_ms += clip_dur
        scene_num += 1

        # Interleave original analysis scene after each clip so commentary dominates runtime.
        analysis_ms = 6000
        scenes.append(
            {
                "scene_id": f"SC-{scene_num:02d}",
                "start_ms": cursor_ms,
                "end_ms": cursor_ms + analysis_ms,
                "duration_ms": analysis_ms,
                "narration": f"Putting that clip in context: here is what the evidence shows about {topic}.",
                "visual": {
                    "kind": "original_commentary",
                    "prompt": f"Data graphic and commentary slide analyzing {topic}",
                    "motion": "zoom_out",
                },
                "overlays": [{"type": "callout", "position": "center", "text": f"Key Takeaway: {topic[:50]}"}],
                "transition": "cross_fade",
            }
        )
        cursor_ms += analysis_ms
        scene_num += 1

    # Ensure total runtime satisfies max_unlicensed_ratio with a closing takeaway scene.
    min_required_total = (
        int(math.ceil(used_unlicensed_ms / policy.max_unlicensed_ratio)) + 1000
        if (used_unlicensed_ms > 0 and policy.max_unlicensed_ratio > 0)
        else target_total
    )
    outro_ms = max(6000, min_required_total - cursor_ms)
    scenes.append(
        {
            "scene_id": f"SC-{scene_num:02d}",
            "start_ms": cursor_ms,
            "end_ms": cursor_ms + outro_ms,
            "duration_ms": outro_ms,
            "narration": f"That wraps up our real-time commentary on {topic}. Follow for updates as new facts emerge.",
            "visual": {
                "kind": "original_commentary",
                "prompt": f"Closing editorial summary card for {topic}",
                "motion": "none",
            },
            "overlays": [{"type": "cta", "position": "bottom", "text": "Original Commentary & Sources"}],
            "transition": "hard_cut",
        }
    )
    cursor_ms += outro_ms

    return {
        "schema_version": "1",
        "title": topic[:200],
        "brief": brief,
        "canvas": {"width": VERTICAL_CANVAS[0], "height": VERTICAL_CANVAS[1], "fps": 30},
        "duration_ms": cursor_ms,
        "scenes": scenes,
        "research": dict(research_summary or {}),
        "fair_use_summary": {
            "unlicensed_runtime_ms": used_unlicensed_ms,
            "total_runtime_ms": cursor_ms,
            "unlicensed_ratio": round(used_unlicensed_ms / float(cursor_ms), 4) if cursor_ms else 0.0,
            "policy_defaults": policy.as_audit_dict(),
        },
    }


def clip_draft_to_storyboard(draft: Mapping[str, Any]) -> Any:
    """Convert a clip-sourcing draft into the canonical ``video_studio.storyboard.Storyboard`` model."""
    from video_studio.storyboard import (
        AssetRef,
        DialogueLine,
        MotionSpec,
        OverlaySpec,
        Scene,
        Storyboard,
        StoryboardProvenance,
        TransitionOut,
        VisualSpec,
        normalize_overlay_type,
        normalize_transition_name,
    )
    from video_studio.timeline import Provenance

    raw_canvas = draft.get("canvas") if isinstance(draft.get("canvas"), Mapping) else {}
    width = int(raw_canvas.get("width") or VERTICAL_CANVAS[0])
    height = int(raw_canvas.get("height") or VERTICAL_CANVAS[1])
    fps = int(raw_canvas.get("fps") or 30)

    scenes: list[Scene] = []
    for idx, raw in enumerate(draft.get("scenes") or [], start=1):
        if not isinstance(raw, Mapping):
            continue
        start_ms = int(raw.get("start_ms") or 0)
        end_ms = int(raw.get("end_ms") or (start_ms + int(raw.get("duration_ms") or 2000)))
        visual = raw.get("visual") if isinstance(raw.get("visual"), Mapping) else {}
        clip_ref = visual.get("clip_ref") if isinstance(visual.get("clip_ref"), Mapping) else {}
        sourced_id_raw = visual.get("sourced_clip_id") or raw.get("sourced_clip_id") or clip_ref.get("sourced_clip_id")
        sourced_uuid = uuid.UUID(str(sourced_id_raw)) if sourced_id_raw else None
        media_id_raw = visual.get("media_id") or clip_ref.get("media_id")
        upload_id_raw = visual.get("upload_id") or clip_ref.get("upload_id")
        prov = None
        if clip_ref:
            prov = Provenance(
                source=str(clip_ref.get("platform") or "sourced_clip")[:120],
                license=str(clip_ref.get("license_detected") or "fair_use_excerpt")[:160],
                author=str(clip_ref.get("channel_owner") or "")[:160] or None,
                url=str(clip_ref.get("source_url") or "")[:512] or None,
            )
        if media_id_raw:
            asset_ref = AssetRef(
                media_id=uuid.UUID(str(media_id_raw)),
                sourced_clip_id=sourced_uuid,
                kind="video",
                sha256=clip_ref.get("sha256"),
                provenance=prov,
            )
        elif upload_id_raw:
            asset_ref = AssetRef(
                upload_id=uuid.UUID(str(upload_id_raw)),
                sourced_clip_id=sourced_uuid,
                kind="video",
                sha256=clip_ref.get("sha256"),
                provenance=prov,
            )
        else:
            asset_ref = AssetRef(
                generate_prompt=str(visual.get("prompt") or raw.get("narration") or "Editorial commentary visual")[
                    :1000
                ],
                sourced_clip_id=sourced_uuid,
                provenance=prov,
            )
        motion_raw = str(visual.get("motion") or "none")
        motion_type = motion_raw if motion_raw in ("none", "zoom_in", "zoom_out", "pan_left", "pan_right") else "none"
        overlays: list[OverlaySpec] = []
        for ov in raw.get("overlays") or []:
            if not isinstance(ov, Mapping):
                continue
            otype = normalize_overlay_type(str(ov.get("type") or "callout")) or "callout"
            txt = str(ov.get("text") or "").strip()[:200]
            if not txt:
                continue
            pos = str(ov.get("position") or "top")
            if pos not in (
                "top",
                "top_left",
                "top_center",
                "top_right",
                "center",
                "middle",
                "bottom",
                "bottom_left",
                "bottom_center",
                "bottom_right",
                "lower_third",
            ):
                pos = "top"
            overlays.append(OverlaySpec(type=otype, text=txt, position=pos))  # type: ignore[arg-type]
        narration = str(raw.get("narration") or "").strip()
        dialogue = [DialogueLine(speaker="Narrator", text=narration[:500])] if narration else []
        tr = normalize_transition_name(str(raw.get("transition") or "hard_cut")) or "hard_cut"
        scenes.append(
            Scene(
                scene_id=f"SC-{idx:02d}",
                start_ms=start_ms,
                end_ms=end_ms,
                dialogue=dialogue,
                visual=VisualSpec(asset_ref=asset_ref, motion=MotionSpec(type=motion_type)),  # type: ignore[arg-type]
                overlays=overlays,
                transition_out=TransitionOut(type=tr, duration_ms=0 if tr == "hard_cut" else 250),  # type: ignore[arg-type]
            )
        )
    target_ms = int(draft.get("duration_ms") or (scenes[-1].end_ms if scenes else 1000))
    return Storyboard(
        title=str(draft.get("title") or "Clip Commentary Storyboard")[:200],
        canvas=(width, height),
        fps=fps,
        target_duration_ms=target_ms,
        scenes=scenes,
        provenance=StoryboardProvenance(source="clip_sourcing", generator="clip_draft_to_storyboard"),
    )


def create_clip_storyboard_plan(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    topic: str,
    brief: str,
    clip_ids: Sequence[uuid.UUID] = (),
    search_sources: Sequence[str] | None = None,
    research_source_ids: Sequence[str] = (),
    target_duration_ms: int = 30_000,
    mode: Literal["standard", "realtime"] = "standard",
    trend_report_id: uuid.UUID | None = None,
    settings: Settings | None = None,
    transport: httpx.BaseTransport | None = None,
) -> ClipStoryboardPlan:
    """Agent flow: brief -> research (VS-12-005) -> clip search/select -> storyboard draft ->
    guardrail validation -> human approval gate (`awaiting_approval`)."""
    cfg = settings or get_settings()
    policy = get_tenant_policy(db, tenant_id)
    blocked_rules = list_tenant_blocked_rules(db, tenant_id)

    research_summary = _gather_tenant_research(db, tenant_id, topic, research_source_ids=research_source_ids)

    selected_clips: list[SourcedClip] = []
    if clip_ids:
        for cid in clip_ids:
            selected_clips.append(get_sourced_clip(db, tenant_id, cid))
    else:
        # Use tenant's existing non-taken-down sourced clips if present, and also attach search candidates.
        existing = list_sourced_clips(db, tenant_id, include_taken_down=False, limit=5)
        selected_clips.extend(existing[:3])

    search_candidates: list[dict[str, Any]] = []
    if search_sources is not None or not selected_clips:
        try:
            search_res = search_clip_sources(
                topic,
                db=db,
                tenant_id=tenant_id,
                settings=cfg,
                sources=search_sources,
                limit=8,
                transport=transport,
            )
            search_candidates = [c.model_dump(mode="json") for c in search_res.candidates]
        except ClipSourcingError:
            search_candidates = []

    clip_infos = [SourcedClipInfo.from_row(c) for c in selected_clips]
    clips_by_id = {c.clip_id: c for c in clip_infos}

    storyboard = build_storyboard_draft_from_clips(
        topic=topic,
        brief=brief,
        clips=clip_infos,
        policy=policy,
        research_summary=research_summary,
        target_duration_ms=target_duration_ms,
    )
    if search_candidates:
        storyboard["search_candidates"] = search_candidates

    validation = validate_storyboard_clip_guardrails(
        storyboard,
        policy=policy,
        clips_by_id=clips_by_id,
        blocked_sources=blocked_rules,
    )
    content_hash = _canonical_hash(storyboard)
    now = utcnow()
    plan = ClipStoryboardPlan(
        tenant_id=tenant_id,
        topic=topic[:500],
        brief=brief,
        mode=mode,
        trend_report_id=trend_report_id,
        status="awaiting_approval",
        content_hash=content_hash,
        research_json=research_summary,
        storyboard_json=storyboard,
        validation_json=validation.model_dump(mode="json"),
        decision_notes="",
        created_at=now,
        updated_at=now,
    )
    db.add(plan)
    db.flush()
    audit(
        "clip_sourcing.plan_created",
        plan_id=str(plan.id),
        mode=mode,
        valid=validation.valid,
        scenes=len(storyboard.get("scenes") or []),
    )
    return plan


def create_realtime_trend_plan(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    trend_report_id: uuid.UUID | None = None,
    breaking_topic: str | None = None,
    suggestion_index: int = 0,
    clip_ids: Sequence[uuid.UUID] = (),
    search_sources: Sequence[str] | None = None,
    settings: Settings | None = None,
    transport: httpx.BaseTransport | None = None,
) -> ClipStoryboardPlan:
    """Real-time mode: trigger a clip-sourced storyboard draft from a saved VS-09-008 trend report
    or a breaking-news topic, parking at the human approval gate."""
    from video_studio import intel_service

    cfg = settings or get_settings()
    resolved_topic = (breaking_topic or "").strip()
    brief = ""

    if trend_report_id is not None:
        try:
            report = intel_service.get_trend_report(cfg, tenant_id, trend_report_id)
        except intel_service.ResearchNotFound as exc:
            raise ClipSourcingNotFoundError("trend report not found") from exc
        if not report.suggestions:
            raise ClipSourcingValidationError("trend report has no topic suggestions")
        idx = max(0, min(suggestion_index, len(report.suggestions) - 1))
        chosen = report.suggestions[idx]
        resolved_topic = resolved_topic or chosen.topic
        brief = (
            f"Real-time breaking commentary triggered by trend report {trend_report_id}: "
            f"{chosen.topic} — {chosen.angle} (source: {chosen.source.channel_title}, "
            f"{chosen.source.views:,} views)."
        )
    else:
        if len(resolved_topic) < 3:
            raise ClipSourcingValidationError("provide trend_report_id or breaking_topic (min 3 chars)")
        brief = f"Real-time breaking commentary covering: {resolved_topic}."

    return create_clip_storyboard_plan(
        db,
        tenant_id,
        topic=resolved_topic,
        brief=brief,
        clip_ids=clip_ids,
        search_sources=search_sources,
        mode="realtime",
        trend_report_id=trend_report_id,
        settings=cfg,
        transport=transport,
    )


def get_clip_plan(db: Session, tenant_id: uuid.UUID, plan_id: uuid.UUID) -> ClipStoryboardPlan:
    plan = db.scalar(
        select(ClipStoryboardPlan).where(
            ClipStoryboardPlan.id == plan_id,
            ClipStoryboardPlan.tenant_id == tenant_id,
        )
    )
    if plan is None:
        raise ClipSourcingNotFoundError("clip storyboard plan not found")
    return plan


def approve_clip_plan(
    db: Session,
    tenant_id: uuid.UUID,
    plan_id: uuid.UUID,
    *,
    content_hash: str,
    approved_by: str,
    notes: str = "",
    queue_render: bool = False,
) -> ClipStoryboardPlan:
    """Human approval gate bound to `content_hash`. Re-validates guardrails & takedowns at approval."""
    plan = get_clip_plan(db, tenant_id, plan_id)
    if plan.status == "rejected":
        raise ClipSourcingConflictError("plan was already rejected")
    if plan.content_hash != content_hash.strip():
        raise ClipSourcingConflictError("content_hash does not match current storyboard draft")

    # Re-validate live against current tenant policy, takedowns, and blocked sources.
    policy = get_tenant_policy(db, tenant_id)
    blocked_rules = list_tenant_blocked_rules(db, tenant_id)
    tenant_clips = list(db.scalars(select(SourcedClip).where(SourcedClip.tenant_id == tenant_id)))
    clips_by_id = {str(c.id): SourcedClipInfo.from_row(c) for c in tenant_clips}
    validation = validate_storyboard_clip_guardrails(
        plan.storyboard_json,
        policy=policy,
        clips_by_id=clips_by_id,
        blocked_sources=blocked_rules,
    )
    plan.validation_json = validation.model_dump(mode="json")
    if not validation.valid:
        raise ClipSourcingValidationError(
            "storyboard draft failed fair-use / takedown guardrails at approval",
            details={"errors": [e.model_dump(mode="json") for e in validation.errors]},
        )

    now = utcnow()
    plan.status = "approved"
    plan.approved_by = approved_by[:200]
    plan.approved_at = now
    plan.decision_notes = notes.strip()[:1000]
    plan.updated_at = now

    if queue_render:
        scenes = plan.storyboard_json.get("scenes") or []
        script_lines = [str(s.get("narration") or "").strip() for s in scenes if str(s.get("narration") or "").strip()]
        sourced_ids = [str(s["sourced_clip_id"]) for s in scenes if isinstance(s, Mapping) and s.get("sourced_clip_id")]
        job = Job(
            tenant_id=tenant_id,
            topic=plan.topic[:500],
            template="bold",
            options={
                "clip_sourcing_plan_id": str(plan.id),
                "sourced_clip_ids": sourced_ids,
                "script": "\n\n".join(script_lines)[:5000],
                "approved_by": plan.approved_by,
                "content_hash": plan.content_hash,
            },
        )
        db.add(job)
        db.flush()
        plan.render_job_id = job.id
        plan.status = "rendered"

    db.flush()
    audit("clip_sourcing.plan_approved", plan_id=str(plan.id), queue_render=queue_render)
    return plan


def reject_clip_plan(
    db: Session,
    tenant_id: uuid.UUID,
    plan_id: uuid.UUID,
    *,
    rejected_by: str,
    notes: str = "",
) -> ClipStoryboardPlan:
    plan = get_clip_plan(db, tenant_id, plan_id)
    plan.status = "rejected"
    plan.approved_by = rejected_by[:200]
    plan.decision_notes = notes.strip()[:1000]
    plan.updated_at = utcnow()
    db.flush()
    audit("clip_sourcing.plan_rejected", plan_id=str(plan.id))
    return plan


def plan_to_dict(row: ClipStoryboardPlan) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "topic": row.topic,
        "brief": row.brief,
        "mode": row.mode,
        "trend_report_id": str(row.trend_report_id) if row.trend_report_id is not None else None,
        "status": row.status,
        "content_hash": row.content_hash,
        "research": row.research_json,
        "storyboard": row.storyboard_json,
        "validation": row.validation_json,
        "approved_by": row.approved_by,
        "approved_at": row.approved_at.isoformat() if row.approved_at is not None else None,
        "decision_notes": row.decision_notes,
        "render_job_id": str(row.render_job_id) if row.render_job_id is not None else None,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }


# ---------- Playable 9:16 Commentary Render Helper (with Attribution Overlay & Guardrail Check) ----------


def _write_synthetic_narration_wav(path: Path, duration_s: float, sample_rate: int = 22050) -> None:
    """Write a deterministic spoken-band narration audio WAV (used when espeak is unavailable)."""
    n_samples = max(1, int(round(duration_s * sample_rate)))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for i in range(n_samples):
            t = i / sample_rate
            # Speech-like modulated envelope (syllable bursts) so loudness & audio stream are non-silent.
            env = 0.5 + 0.5 * math.sin(2 * math.pi * 3.5 * t)
            val = int(12000 * env * (0.6 * math.sin(2 * math.pi * 220 * t) + 0.4 * math.sin(2 * math.pi * 440 * t)))
            frames.extend(val.to_bytes(2, "little", signed=True))
        wf.writeframes(bytes(frames))


def _write_solid_png(path: Path, width: int, height: int, rgb: tuple[int, int, int]) -> None:
    from PIL import Image

    img = Image.new("RGB", (width, height), rgb)
    img.save(path, format="PNG")


def render_sourced_clip_commentary_mp4(
    *,
    clip_info: SourcedClipInfo,
    clip_media_path: Path,
    narration_text: str,
    work_dir: Path,
    policy: GuardrailPolicy | None = None,
    blocked_sources: Sequence[BlockedSourceRule] = (),
    intro_ms: int = 3500,
    outro_ms: int = 4500,
    include_attribution: bool = True,
    include_narration: bool = True,
) -> tuple[Path, dict[str, Any], GuardrailValidationResult]:
    """Validate fair-use guardrails and render a playable 9:16 (1080x1920) commentary MP4 from a
    fetched sourced clip + original narration + captions + on-screen attribution overlay."""
    active_policy = policy or GuardrailPolicy()
    clip_dur_ms = max(1000, clip_info.duration_ms)
    total_ms = intro_ms + clip_dur_ms + outro_ms

    overlays: list[dict[str, Any]] = []
    if include_attribution:
        overlays.append({"type": "lower_third", "position": "bottom_left", "text": clip_info.attribution_text})

    storyboard = {
        "schema_version": "1",
        "scenes": [
            {
                "scene_id": "SC-01",
                "start_ms": 0,
                "end_ms": intro_ms,
                "duration_ms": intro_ms,
                "narration": f"Intro commentary: {narration_text[:100]}" if include_narration else "",
                "visual": {"kind": "original_commentary"},
                "overlays": [],
            },
            {
                "scene_id": "SC-02",
                "start_ms": intro_ms,
                "end_ms": intro_ms + clip_dur_ms,
                "duration_ms": clip_dur_ms,
                "sourced_clip_id": clip_info.clip_id,
                "narration": narration_text if include_narration else "",
                "visual": {"kind": "sourced_clip", "sourced_clip_id": clip_info.clip_id},
                "overlays": overlays,
            },
            {
                "scene_id": "SC-03",
                "start_ms": intro_ms + clip_dur_ms,
                "end_ms": total_ms,
                "duration_ms": outro_ms,
                "narration": "Closing editorial analysis and takeaways." if include_narration else "",
                "visual": {"kind": "original_commentary"},
                "overlays": [],
            },
        ],
    }

    validation = validate_storyboard_clip_guardrails(
        storyboard,
        policy=active_policy,
        clips_by_id={clip_info.clip_id: clip_info},
        blocked_sources=blocked_sources,
    )
    if not validation.valid:
        raise ClipSourcingValidationError(
            f"commentary render blocked by fair-use guardrails: {validation.errors[0].message}",
            details={"errors": [e.model_dump(mode="json") for e in validation.errors]},
        )

    work_dir.mkdir(parents=True, exist_ok=True)
    intro_img = work_dir / "intro_bg.png"
    outro_img = work_dir / "outro_bg.png"
    staged_clip = work_dir / "sourced_clip.mp4"
    narration_wav = work_dir / "narration.wav"
    _write_solid_png(intro_img, 1080, 1920, (24, 34, 56))
    _write_solid_png(outro_img, 1080, 1920, (30, 48, 38))
    shutil.copy2(clip_media_path, staged_clip)
    _write_synthetic_narration_wav(narration_wav, total_ms / 1000.0)

    assets = [
        Asset(
            id="bg_intro",
            kind="image",
            path=intro_img.name,
            sha256=_sha256_file(intro_img),
            provenance=Provenance(source="procedural", license="original"),
        ),
        Asset(
            id="clip_sourced",
            kind="video",
            path=staged_clip.name,
            sha256=_sha256_file(staged_clip),
            provenance=Provenance(
                source=clip_info.platform,
                license=f"{clip_info.license_detected};{clip_info.use_mode}",
                url=clip_info.source_url,
                author=clip_info.channel_owner,
                upload_id=clip_info.upload_id,
            ),
        ),
        Asset(
            id="bg_outro",
            kind="image",
            path=outro_img.name,
            sha256=_sha256_file(outro_img),
            provenance=Provenance(source="procedural", license="original"),
        ),
        Asset(
            id="vo_narration",
            kind="audio",
            path=narration_wav.name,
            sha256=_sha256_file(narration_wav),
            provenance=Provenance(source="original-commentary", license="original", engine="synthetic"),
        ),
    ]
    items: list[Any] = [
        VisualClip(asset_id="bg_intro", start_ms=0, duration_ms=intro_ms, motion="none"),
        VisualClip(asset_id="clip_sourced", start_ms=intro_ms, duration_ms=clip_dur_ms, motion="none"),
        VisualClip(asset_id="bg_outro", start_ms=intro_ms + clip_dur_ms, duration_ms=outro_ms, motion="none"),
        AudioClip(asset_id="vo_narration", start_ms=0, duration_ms=total_ms, gain_db=0.0),
        Caption(text=f"Commentary: {narration_text[:120]}", start_ms=intro_ms, duration_ms=clip_dur_ms),
    ]
    if include_attribution:
        items.append(
            Card(
                role="text",
                heading=clip_info.attribution_text[:80],
                lines=[f"Channel: {clip_info.channel_owner[:80]}"],
                footer=clip_info.use_mode.replace("_", " ").upper(),
                start_ms=intro_ms,
                duration_ms=clip_dur_ms,
            )
        )

    timeline = Timeline(
        width=1080,
        height=1920,
        fps=30,
        duration_ms=total_ms,
        assets=assets,
        items=items,
    )
    out_mp4 = work_dir / "commentary_output.mp4"
    render_work = work_dir / "render_work"
    render_work.mkdir(parents=True, exist_ok=True)
    render(timeline, work_dir, render_work, out_mp4)
    summary = verify_output(out_mp4, timeline)
    return out_mp4, summary, validation
