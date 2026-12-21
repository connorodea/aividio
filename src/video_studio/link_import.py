"""Owner-attested YouTube & social video link import with provenance, SSRF guard, and no-DRM enforcement (VS-09-007).

Policy & security invariants:
- Server-side enforced rights attestation: every import requires ``rights_attested=True``, a non-empty
  ``rights_statement`` (10..1000 chars), a non-empty ``attested_by``, a valid ``license_basis``, and a
  timezone-aware ``attested_at`` timestamp. The attestation statement is persisted in PostgreSQL
  (``link_imports``), returned on provenance endpoints, written to ``provenance.json``, and propagated
  into ``timeline.json`` when the imported video is captioned/rendered.
- SSRF guard: HTTPS only, no embedded credentials, every host and redirect hop must resolve exclusively
  to public IP addresses via ``video_studio.providers.netguard.public_addresses``. Direct downloads pin
  the resolved IP and send an explicit ``Host`` header + SNI hostname.
- Platform terms & no DRM circumvention: ``yt-dlp`` (Unlicense) is invoked ONLY after rights attestation
  is validated, using ``video_studio.proc.run_bounded`` (safe child process isolation), scrubbed environment,
  ``--no-playlist``, ``--no-exec``, ``--proto https``, and ``--max-filesize``. Metadata and format tables
  are inspected for DRM flags before download; DRM-protected media is refused and never decrypted.
- Dynamic plan limits: file size and duration caps are derived dynamically from the tenant's plan
  (``upload_api.max_bytes`` / ``upload_api.max_seconds``), never hard-coded.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import uuid
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Final, Literal, Protocol
from urllib.parse import parse_qs, urljoin, urlsplit, urlunsplit

import httpx
from pydantic import BaseModel

from video_studio import ingest, storage
from video_studio.db import LinkImport, Upload, UploadStatus, session_scope, utcnow
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.providers import netguard
from video_studio.providers.base import ProviderError
from video_studio.render import RenderError
from video_studio.timeline import Provenance

log = logging.getLogger(__name__)

LinkPlatform = Literal[
    "youtube",
    "tiktok",
    "instagram",
    "x",
    "vimeo",
    "linkedin",
    "reddit",
    "twitch",
    "facebook",
    "direct",
]

LicenseBasis = Literal["owner", "authorized-license", "public-domain", "creative-commons"]
LICENSE_BASES: Final[tuple[LicenseBasis, ...]] = (
    "owner",
    "authorized-license",
    "public-domain",
    "creative-commons",
)

LINK_IMPORT_STATUSES: Final[tuple[str, ...]] = ("queued", "running", "succeeded", "failed", "cancelled")
MAX_URL_LENGTH: Final[int] = 2048
MIN_RIGHTS_STATEMENT_LEN: Final[int] = 10
MAX_RIGHTS_STATEMENT_LEN: Final[int] = 1000
MAX_REDIRECTS: Final[int] = 3
YTDLP_PROBE_TIMEOUT_S: Final[int] = 45
YTDLP_DOWNLOAD_TIMEOUT_S: Final[int] = 300
_SAFE_ENV_KEYS: Final[tuple[str, ...]] = ("PATH", "TMPDIR", "LANG", "LC_ALL", "HOME")
_DEFAULT_SAFE_PATH: Final[str] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"

_YOUTUBE_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_-]{11}$")
_VIMEO_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9]{4,15}$")
_TIKTOK_ID_RE: Final[re.Pattern[str]] = re.compile(r"/video/([0-9]{6,25})")
_X_STATUS_RE: Final[re.Pattern[str]] = re.compile(r"/status(?:es)?/([0-9]{6,25})")
_IG_SHORTCODE_RE: Final[re.Pattern[str]] = re.compile(r"/(?:reel|reels|p|tv)/([A-Za-z0-9_-]{5,32})")
_DRM_MARKERS: Final[tuple[str, ...]] = ("widevine", "playready", "fairplay", "clearkey", "drm_protected", "cenc")


class PlatformSpec(BaseModel):
    """Public metadata describing one supported link-import platform."""

    id: LinkPlatform
    label: str
    hosts: tuple[str, ...]
    downloader: Literal["yt-dlp", "http"]
    requires_rights_attestation: bool = True
    drm_circumvention_allowed: bool = False
    notes: str


PLATFORM_SPECS: Final[tuple[PlatformSpec, ...]] = (
    PlatformSpec(
        id="youtube",
        label="YouTube",
        hosts=("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"),
        downloader="yt-dlp",
        notes="Owner-attested YouTube videos and Shorts (non-DRM only; playlist links disabled).",
    ),
    PlatformSpec(
        id="tiktok",
        label="TikTok",
        hosts=("tiktok.com", "www.tiktok.com", "m.tiktok.com", "vm.tiktok.com"),
        downloader="yt-dlp",
        notes="Owner-attested public TikTok video links (non-DRM only).",
    ),
    PlatformSpec(
        id="instagram",
        label="Instagram",
        hosts=("instagram.com", "www.instagram.com"),
        downloader="yt-dlp",
        notes="Owner-attested public Instagram Reels and video posts (non-DRM only).",
    ),
    PlatformSpec(
        id="x",
        label="X (Twitter)",
        hosts=("x.com", "www.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"),
        downloader="yt-dlp",
        notes="Owner-attested public X/Twitter video status links (non-DRM only).",
    ),
    PlatformSpec(
        id="vimeo",
        label="Vimeo",
        hosts=("vimeo.com", "www.vimeo.com", "player.vimeo.com"),
        downloader="yt-dlp",
        notes="Owner-attested public Vimeo links (non-DRM only).",
    ),
    PlatformSpec(
        id="linkedin",
        label="LinkedIn",
        hosts=("linkedin.com", "www.linkedin.com"),
        downloader="yt-dlp",
        notes="Owner-attested public LinkedIn video post links (non-DRM only).",
    ),
    PlatformSpec(
        id="reddit",
        label="Reddit",
        hosts=("reddit.com", "www.reddit.com", "old.reddit.com", "v.redd.it"),
        downloader="yt-dlp",
        notes="Owner-attested public Reddit video links (non-DRM only).",
    ),
    PlatformSpec(
        id="twitch",
        label="Twitch",
        hosts=("twitch.tv", "www.twitch.tv", "clips.twitch.tv"),
        downloader="yt-dlp",
        notes="Owner-attested public Twitch VODs and clips (non-DRM only).",
    ),
    PlatformSpec(
        id="facebook",
        label="Facebook",
        hosts=("facebook.com", "www.facebook.com", "m.facebook.com", "fb.watch"),
        downloader="yt-dlp",
        notes="Owner-attested public Facebook video/reel links (non-DRM only).",
    ),
    PlatformSpec(
        id="direct",
        label="Direct HTTPS media link",
        hosts=(),
        downloader="http",
        notes="Owner-attested direct public HTTPS media file URL (MP4/MOV/MKV/WebM) with pinned-IP SSRF guard.",
    ),
)

_HOST_TO_PLATFORM: Final[dict[str, LinkPlatform]] = {host: spec.id for spec in PLATFORM_SPECS for host in spec.hosts}
PLATFORMS_BY_ID: Final[dict[LinkPlatform, PlatformSpec]] = {spec.id: spec for spec in PLATFORM_SPECS}


# ---------- errors ----------


class LinkImportError(Exception):
    """Base error for link-import validation and policy checks."""

    status_code: int = 400

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


class LinkImportValidationError(LinkImportError):
    status_code: int = 422


class LinkRightsAttestationError(LinkImportValidationError):
    status_code: int = 422


class LinkSsrfError(LinkImportValidationError):
    status_code: int = 422


class DrmProtectedError(LinkImportValidationError):
    status_code: int = 422


class LinkImportNotFoundError(LinkImportError):
    status_code: int = 404


class LinkImportConflictError(LinkImportError):
    status_code: int = 409


class LinkImportUnavailableError(LinkImportError):
    status_code: int = 503


# ---------- validation & classification ----------


@dataclass(frozen=True, slots=True)
class LinkRightsAttestation:
    """Validated user rights statement for a link import."""

    rights_attested: bool
    rights_statement: str
    attested_by: str
    attested_at: datetime
    license_basis: LicenseBasis = "owner"
    attribution: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "rights_attested": self.rights_attested,
            "rights_statement": self.rights_statement,
            "license_basis": self.license_basis,
            "attested_by": self.attested_by,
            "attested_at": self.attested_at.isoformat(),
            "attribution": self.attribution,
        }


def validate_link_rights(
    *,
    rights_attested: Any,
    rights_statement: Any,
    attested_by: Any,
    license_basis: Any = "owner",
    attested_at: datetime | None = None,
    attribution: str | None = None,
) -> LinkRightsAttestation:
    """Server-side validation of mandatory rights attestation. Raises LinkRightsAttestationError (422)."""
    if type(rights_attested) is not bool or rights_attested is not True:
        raise LinkRightsAttestationError(
            "rights attestation is required: rights_attested must be explicitly true to confirm you own or hold "
            "rights to import this content"
        )
    if not isinstance(rights_statement, str):
        raise LinkRightsAttestationError("rights_statement must be a non-empty string")
    clean_stmt = " ".join(rights_statement.split())
    if len(clean_stmt) < MIN_RIGHTS_STATEMENT_LEN:
        raise LinkRightsAttestationError(
            f"rights_statement must be at least {MIN_RIGHTS_STATEMENT_LEN} characters stating ownership or rights"
        )
    if len(clean_stmt) > MAX_RIGHTS_STATEMENT_LEN:
        raise LinkRightsAttestationError(f"rights_statement must be at most {MAX_RIGHTS_STATEMENT_LEN} characters")

    if not isinstance(attested_by, str) or not attested_by.strip():
        raise LinkRightsAttestationError("attested_by must be a non-empty string identifying the attesting party")
    clean_by = re.sub(r"[\r\n;]+", " ", attested_by).strip()[:160]
    if not clean_by:
        raise LinkRightsAttestationError("attested_by must contain printable characters")

    if license_basis not in LICENSE_BASES:
        raise LinkRightsAttestationError(f"license_basis must be one of {', '.join(LICENSE_BASES)}")

    ts = utcnow() if attested_at is None else attested_at
    if not isinstance(ts, datetime) or ts.tzinfo is None or ts.utcoffset() is None:
        raise LinkRightsAttestationError("attested_at must be a timezone-aware datetime")

    clean_attr: str | None = None
    if attribution is not None:
        stripped = re.sub(r"[\r\n]+", " ", str(attribution)).strip()[:200]
        clean_attr = stripped or None

    return LinkRightsAttestation(
        rights_attested=True,
        rights_statement=clean_stmt,
        attested_by=clean_by,
        attested_at=ts,
        license_basis=license_basis,
        attribution=clean_attr,
    )


@dataclass(frozen=True, slots=True)
class ParsedImportUrl:
    """Validated, SSRF-checked, normalized URL with platform classification."""

    raw_url: str
    canonical_url: str
    platform: LinkPlatform
    host: str
    port: int
    external_video_id: str | None
    downloader: Literal["yt-dlp", "http"]


def _extract_youtube_id(host: str, path: str, query: str) -> str | None:
    segments = [s for s in path.split("/") if s]
    if host == "youtu.be":
        return segments[0] if segments and _YOUTUBE_ID_RE.match(segments[0]) else None
    if segments and segments[0] == "watch":
        vals = parse_qs(query).get("v")
        if vals and _YOUTUBE_ID_RE.match(vals[0]):
            return vals[0]
        return None
    if len(segments) >= 2 and segments[0] in {"shorts", "embed", "live", "v"}:
        return segments[1] if _YOUTUBE_ID_RE.match(segments[1]) else None
    return None


def _extract_external_id(platform: LinkPlatform, host: str, path: str, query: str) -> str | None:
    if platform == "youtube":
        return _extract_youtube_id(host, path, query)
    if platform == "vimeo":
        segs = [s for s in path.split("/") if s]
        for seg in reversed(segs):
            if _VIMEO_ID_RE.match(seg):
                return seg
        return None
    if platform == "tiktok":
        m = _TIKTOK_ID_RE.search(path)
        return m.group(1) if m else None
    if platform == "x":
        m = _X_STATUS_RE.search(path)
        return m.group(1) if m else None
    if platform == "instagram":
        m = _IG_SHORTCODE_RE.search(path)
        return m.group(1) if m else None
    return None


def _canonical_url(platform: LinkPlatform, host: str, port: int, path: str, query: str, ext_id: str | None) -> str:
    if platform == "youtube" and ext_id:
        return f"https://www.youtube.com/watch?v={ext_id}"
    netloc = host if port == 443 else f"{host}:{port}"
    # Strip query string on direct/social links when canonicalizing provenance unless needed for platform locator,
    # so signed query tokens or tracking parameters are not leaked in provenance records.
    if platform == "direct":
        return urlunsplit(("https", netloc, path or "/", "", ""))
    if platform == "youtube":
        return urlunsplit(("https", netloc, path or "/", query, ""))
    return urlunsplit(("https", netloc, path or "/", "", ""))


def classify_platform(host: str) -> LinkPlatform:
    lowered = host.lower().rstrip(".")
    return _HOST_TO_PLATFORM.get(lowered, "direct")


def validate_import_url(url: str, *, check_dns: bool = True) -> ParsedImportUrl:
    """Validate URL syntax, HTTPS-only, no credentials, platform detection, and public-IP SSRF guard."""
    if not isinstance(url, str):
        raise LinkImportValidationError("url must be a string")
    cleaned = url.strip()
    if not cleaned or len(cleaned) > MAX_URL_LENGTH:
        raise LinkImportValidationError(f"url must be between 1 and {MAX_URL_LENGTH} characters")
    if any(ord(ch) < 32 or ch.isspace() for ch in cleaned):
        raise LinkImportValidationError("url must not contain whitespace or control characters")
    try:
        parts = urlsplit(cleaned)
        port = parts.port
    except ValueError as exc:
        raise LinkImportValidationError("url is not a valid HTTPS URL") from exc
    if parts.scheme != "https" or not parts.hostname:
        raise LinkImportValidationError("only public https:// links can be imported")
    if parts.username is not None or parts.password is not None:
        raise LinkImportValidationError("url must not contain embedded username or password")
    if parts.fragment:
        # Strip fragment cleanly
        cleaned = urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))

    resolved_port = port or 443
    host = parts.hostname.lower().rstrip(".")
    if check_dns:
        try:
            netguard.public_addresses(host, resolved_port)
        except ProviderError as exc:
            raise LinkSsrfError(f"cannot import that link: {exc}") from exc

    platform = classify_platform(host)
    ext_id = _extract_external_id(platform, host, parts.path, parts.query)
    if platform == "youtube" and not ext_id:
        raise LinkImportValidationError(
            "YouTube link must point to a single video or Short (playlist and channel URLs are not supported)"
        )
    spec = PLATFORMS_BY_ID[platform]
    canonical = _canonical_url(platform, host, resolved_port, parts.path, parts.query, ext_id)
    return ParsedImportUrl(
        raw_url=cleaned,
        canonical_url=canonical,
        platform=platform,
        host=host,
        port=resolved_port,
        external_video_id=ext_id,
        downloader=spec.downloader,
    )


# ---------- no-DRM guard ----------


def _format_is_drm(fmt: Mapping[str, Any]) -> bool:
    for key in ("has_drm", "_has_drm", "drm", "is_drm", "drm_protected"):
        val = fmt.get(key)
        if val is True or (isinstance(val, str) and val.strip().lower() not in ("", "false", "0", "none", "no")):
            return True
    for text_key in ("format_note", "protocol", "format"):
        text = str(fmt.get(text_key) or "").lower()
        if any(marker in text for marker in _DRM_MARKERS):
            return True
    return False


def check_no_drm(metadata: Mapping[str, Any]) -> None:
    """Reject DRM-protected media strictly; Video Studio never circumvents DRM."""
    for key in ("_has_drm", "has_drm", "is_drm", "drm", "drm_protected"):
        val = metadata.get(key)
        if val is True or (isinstance(val, str) and val.strip().lower() not in ("", "false", "0", "none", "no")):
            raise DrmProtectedError("DRM-protected media cannot be imported; Video Studio does not circumvent DRM")
    formats = metadata.get("formats")
    if isinstance(formats, list) and formats:
        dict_formats = [f for f in formats if isinstance(f, Mapping)]
        if dict_formats and all(_format_is_drm(f) for f in dict_formats):
            raise DrmProtectedError(
                "all available streams for this link are DRM-protected; Video Studio does not circumvent DRM"
            )


# ---------- download adapters ----------


@dataclass(frozen=True, slots=True)
class DownloadedMedia:
    """Result returned by a LinkDownloadAdapter before ingest.finalize() verification."""

    path: Path
    filename: str
    downloader: str
    source_title: str | None = None
    source_author: str | None = None
    external_video_id: str | None = None
    drm_checked: bool = True


class LinkDownloadAdapter(Protocol):
    """Pluggable download adapter (direct pinned-IP HTTP, yt-dlp subprocess, or test stub)."""

    name: str

    def download(
        self,
        parsed: ParsedImportUrl,
        dest_dir: Path,
        *,
        max_bytes: int,
        max_seconds: int,
        attestation: LinkRightsAttestation,
        filename_hint: str | None = None,
    ) -> DownloadedMedia: ...


# Test hooks (None in production; tests inject deterministic mock adapters/transports so no live internet is used).
fetch_transport: httpx.BaseTransport | None = None
download_adapter_override: LinkDownloadAdapter | None = None


def _scrubbed_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k in _SAFE_ENV_KEYS and v}
    env.setdefault("PATH", _DEFAULT_SAFE_PATH)
    return env


def _import_trace(event: str, fields: dict[str, Any]) -> None:
    if event.endswith("receive_response_headers.complete"):
        fields["return_value"] = None
    elif "exception" in fields:
        fields["exception"] = type(fields["exception"]).__name__


def _download_pinned_https(url: str, dest: Path, max_bytes: int, redirects: int = 0) -> str:
    """Download a direct HTTPS URL over its netguard-verified IP, re-checking every redirect hop."""
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username is not None or parts.password is not None:
        raise LinkSsrfError("only public https links without embedded credentials can be imported")
    port = parts.port or 443
    try:
        ip = netguard.public_addresses(parts.hostname, port)[0]
    except ProviderError as exc:
        raise LinkSsrfError(f"cannot import that link: {exc}") from exc
    netloc = f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}"
    target = urlunsplit(("https", netloc, parts.path or "/", parts.query, ""))
    request = httpx.Request(
        "GET",
        target,
        headers={"Accept-Encoding": "identity", "Host": parts.netloc},
        extensions={"sni_hostname": parts.hostname, "timeout": httpx.Timeout(30).as_dict(), "trace": _import_trace},
    )
    with fetch_transport or httpx.HTTPTransport(trust_env=False) as transport:
        with closing(transport.handle_request(request)) as resp:
            if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
                if redirects >= MAX_REDIRECTS:
                    raise RenderError("the link redirects too many times")
                return _download_pinned_https(urljoin(url, resp.headers["location"]), dest, max_bytes, redirects + 1)
            if resp.status_code != 200:
                raise RenderError(f"the link answered HTTP {resp.status_code}")
            length = resp.headers.get("content-length")
            if length is not None and (not length.isascii() or not length.isdecimal() or len(length) > 20):
                raise RenderError("the media source returned an invalid content length")
            if int(length or 0) > max_bytes:
                raise RenderError(f"the file is {length} bytes; this plan accepts {max_bytes}")
            written = 0
            with dest.open("wb") as out:
                for chunk in resp.iter_bytes(1 << 20):
                    written += len(chunk)
                    if written > max_bytes:
                        raise RenderError(f"the file exceeds this plan's {max_bytes}-byte limit")
                    out.write(chunk)
    return url


class DirectHttpAdapter:
    """Pinned-IP HTTPS downloader for direct media links."""

    name = "http"

    def download(
        self,
        parsed: ParsedImportUrl,
        dest_dir: Path,
        *,
        max_bytes: int,
        max_seconds: int,
        attestation: LinkRightsAttestation,
        filename_hint: str | None = None,
    ) -> DownloadedMedia:
        # Defense in depth: re-verify attestation before touching the network.
        validate_link_rights(
            rights_attested=attestation.rights_attested,
            rights_statement=attestation.rights_statement,
            attested_by=attestation.attested_by,
            license_basis=attestation.license_basis,
            attested_at=attestation.attested_at,
            attribution=attestation.attribution,
        )
        raw_name = filename_hint or urlsplit(parsed.canonical_url).path.rstrip("/").rsplit("/", 1)[-1] or "imported.mp4"
        safe_name = ingest.clean_filename(raw_name)
        if "." not in safe_name:
            safe_name = f"{safe_name}.mp4"
        dest = dest_dir / f"{uuid.uuid4().hex}.media"
        _download_pinned_https(parsed.raw_url, dest, max_bytes)
        return DownloadedMedia(
            path=dest,
            filename=safe_name,
            downloader=self.name,
            external_video_id=parsed.external_video_id,
            drm_checked=True,
        )


class YtDlpAdapter:
    """Subprocess yt-dlp adapter for owner-attested YouTube & social links (run_bounded, SSRF + no-DRM guarded)."""

    name = "yt-dlp"

    def __init__(self, binary: str | None = None) -> None:
        self._binary = binary

    def _resolve_bin(self) -> str:
        found = self._binary or shutil.which("yt-dlp")
        if not found:
            raise LinkImportUnavailableError(
                "yt-dlp is not installed on this server (install the 'clips' extra or yt-dlp binary)"
            )
        return found

    def download(
        self,
        parsed: ParsedImportUrl,
        dest_dir: Path,
        *,
        max_bytes: int,
        max_seconds: int,
        attestation: LinkRightsAttestation,
        filename_hint: str | None = None,
    ) -> DownloadedMedia:
        # Defense in depth: yt-dlp ONLY runs with a valid server-verified rights attestation and public HTTPS URL.
        validate_link_rights(
            rights_attested=attestation.rights_attested,
            rights_statement=attestation.rights_statement,
            attested_by=attestation.attested_by,
            license_basis=attestation.license_basis,
            attested_at=attestation.attested_at,
            attribution=attestation.attribution,
        )
        try:
            netguard.require_public_https(parsed.raw_url)
        except ProviderError as exc:
            raise LinkSsrfError(f"cannot import that link: {exc}") from exc

        binary = self._resolve_bin()
        env = _scrubbed_env()

        # Step 1: Probe metadata without downloading; enforce no-DRM and duration/size caps.
        probe_cmd = [
            binary,
            "--dump-single-json",
            "--no-download",
            "--no-playlist",
            "--no-exec",
            "--no-warnings",
            "--proto",
            "https",
            "--socket-timeout",
            "20",
            "--",
            parsed.raw_url,
        ]
        try:
            probe_proc = run_bounded(
                probe_cmd,
                timeout=YTDLP_PROBE_TIMEOUT_S,
                env=env,
                max_stdout_bytes=8 * 1024 * 1024,
                max_stderr_bytes=1024 * 1024,
            )
        except (subprocess.TimeoutExpired, OutputLimitExceeded) as exc:
            raise RenderError("media link inspection timed out or returned excessive metadata") from exc
        if probe_proc.returncode != 0:
            stderr_msg = probe_proc.stderr.decode("utf-8", errors="replace").strip().splitlines()
            reason = stderr_msg[-1][:200] if stderr_msg else "media link could not be inspected"
            if any(m in reason.lower() for m in ("drm", "widevine", "playready", "fairplay")):
                raise DrmProtectedError("DRM-protected media cannot be imported; Video Studio does not circumvent DRM")
            raise RenderError(f"failed to inspect social video link: {reason}")

        try:
            info = json.loads(probe_proc.stdout.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            raise RenderError("media link returned invalid metadata") from exc
        if not isinstance(info, dict):
            raise RenderError("media link returned unsupported metadata")

        check_no_drm(info)

        if info.get("_type") == "playlist" or info.get("entries") is not None:
            raise LinkImportValidationError("playlists cannot be imported; submit a single video URL")

        duration = info.get("duration")
        if isinstance(duration, int | float) and max_seconds > 0 and duration > max_seconds:
            raise RenderError(f"video is {int(duration)} s long; this plan accepts up to {max_seconds} s")

        # Verify any resolved direct URLs in metadata pass the SSRF public-HTTPS guard.
        if isinstance(info.get("url"), str) and info["url"].startswith(("http://", "https://")):
            try:
                netguard.require_public_https(info["url"])
            except ProviderError as exc:
                raise LinkSsrfError(f"resolved media stream refused by SSRF guard: {exc}") from exc

        # Step 2: Download non-DRM stream into isolated temp directory with UUID filename.
        stem = uuid.uuid4().hex
        out_tmpl = str(dest_dir / f"{stem}.%(ext)s")
        dl_cmd = [
            binary,
            "--no-playlist",
            "--no-exec",
            "--no-warnings",
            "--no-progress",
            "--proto",
            "https",
            "--socket-timeout",
            "20",
            "--max-filesize",
            str(max_bytes),
            "--format",
            "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
            "--merge-output-format",
            "mp4",
            "--output",
            out_tmpl,
            "--",
            parsed.raw_url,
        ]
        try:
            dl_proc = run_bounded(
                dl_cmd,
                timeout=YTDLP_DOWNLOAD_TIMEOUT_S,
                env=env,
                max_stdout_bytes=2 * 1024 * 1024,
                max_stderr_bytes=2 * 1024 * 1024,
            )
        except (subprocess.TimeoutExpired, OutputLimitExceeded) as exc:
            raise RenderError("media download timed out") from exc
        if dl_proc.returncode != 0:
            stderr_msg = dl_proc.stderr.decode("utf-8", errors="replace").strip().splitlines()
            reason = stderr_msg[-1][:200] if stderr_msg else "download failed"
            if any(m in reason.lower() for m in ("drm", "widevine", "playready", "fairplay")):
                raise DrmProtectedError("DRM-protected media cannot be imported; Video Studio does not circumvent DRM")
            raise RenderError(f"social video download failed: {reason}")

        downloaded_path: Path | None = None
        for ext in ("mp4", "mov", "mkv", "webm", "m4a", "mp3", "wav"):
            candidate = dest_dir / f"{stem}.{ext}"
            if candidate.is_file():
                downloaded_path = candidate
                break
        if downloaded_path is None:
            raise RenderError("download finished but produced no supported media file")

        ext_id = str(info.get("id") or parsed.external_video_id or "")[:128] or None
        raw_title = str(info.get("title") or "").strip()[:300] or None
        raw_author = str(info.get("uploader") or info.get("channel") or "").strip()[:200] or None
        base_name = filename_hint or (f"{parsed.platform}_{ext_id or stem}{downloaded_path.suffix}")
        safe_name = ingest.clean_filename(base_name)
        if "." not in safe_name:
            safe_name = f"{safe_name}{downloaded_path.suffix}"
        return DownloadedMedia(
            path=downloaded_path,
            filename=safe_name,
            downloader=self.name,
            source_title=raw_title,
            source_author=raw_author,
            external_video_id=ext_id,
            drm_checked=True,
        )


def select_adapter(parsed: ParsedImportUrl) -> LinkDownloadAdapter:
    if download_adapter_override is not None:
        return download_adapter_override
    if parsed.downloader == "http":
        return DirectHttpAdapter()
    return YtDlpAdapter()


# ---------- provenance helpers ----------


def build_provenance_record(
    *,
    platform: str,
    canonical_url: str,
    attestation: LinkRightsAttestation,
    downloader: str,
    external_video_id: str | None = None,
    source_title: str | None = None,
    source_author: str | None = None,
    upload_id: uuid.UUID | None = None,
    sha256: str | None = None,
    size_bytes: int | None = None,
    duration_ms: int | None = None,
    drm_checked: bool = True,
) -> dict[str, Any]:
    """Canonical provenance JSON persisted on LinkImport, written to provenance.json, and exposed by API."""
    return {
        "schema_version": "1",
        "source": f"link_import:{platform}",
        "platform": platform,
        "url": canonical_url,
        "external_video_id": external_video_id,
        "title": source_title,
        "author": source_author,
        "downloader": downloader,
        "drm_checked": drm_checked,
        "rights_attested": attestation.rights_attested,
        "rights_statement": attestation.rights_statement,
        "license_basis": attestation.license_basis,
        "attested_by": attestation.attested_by,
        "attested_at": attestation.attested_at.isoformat(),
        "attribution": attestation.attribution,
        "upload_id": str(upload_id) if upload_id else None,
        "sha256": sha256,
        "size_bytes": size_bytes,
        "duration_ms": duration_ms,
    }


def to_timeline_provenance(row: LinkImport) -> Provenance:
    """Convert a persisted LinkImport into a canonical Timeline Provenance object."""
    stmt = " ".join(row.rights_statement.split())
    license_tag = (
        f"{row.license_basis}; rights_statement={stmt}; "
        f"attested_by={row.attested_by}; attested_at={row.attested_at.isoformat()}"
    )
    return Provenance(
        source=f"link_import:{row.platform}",
        license=license_tag,
        url=row.source_url,
        author=row.attribution or row.source_author or row.attested_by,
        upload_id=str(row.upload_id) if row.upload_id else None,
        content_hash=row.sha256,
    )


def lookup_upload_provenance(
    db, tenant_id: uuid.UUID, upload_id: uuid.UUID | None
) -> tuple[Provenance, dict[str, Any]] | None:
    """If an Upload originated from a tenant-owned LinkImport, return its (Provenance, provenance_dict)."""
    if upload_id is None:
        return None
    from sqlalchemy import select

    row = db.execute(
        select(LinkImport)
        .where(
            LinkImport.tenant_id == tenant_id,
            LinkImport.upload_id == upload_id,
            LinkImport.deleted_at.is_(None),
        )
        .order_by(LinkImport.created_at.desc())
        .limit(1)
    ).scalar_one_or_none()
    if row is None:
        return None
    return to_timeline_provenance(row), dict(row.provenance or {})


# ---------- worker runner ----------


def _mark_link_import_failed(link_import_id: uuid.UUID, tenant_id: uuid.UUID, error: str) -> None:
    with session_scope() as db:
        row = db.get(LinkImport, link_import_id)
        if row is not None and row.tenant_id == tenant_id:
            row.status = "failed"
            row.error = error[:500]
            row.completed_at = utcnow()


def run_link_import(ctx) -> dict[str, Any]:
    """Worker runner for ``kind='link_import'`` jobs (registered in studio.jobs.RUNNERS)."""
    from video_studio import upload_api
    from video_studio.studio import usage as meter
    from video_studio.studio_api import ProjectCreate, make_project

    opts = ctx.options or {}
    link_import_id = uuid.UUID(opts["link_import_id"])
    raw_url = opts["raw_url"]
    filename_hint = opts.get("filename")
    create_project = bool(opts.get("create_project", False))
    project_name = opts.get("name")
    project_folder = opts.get("folder") or "/"

    with session_scope() as db:
        row = db.get(LinkImport, link_import_id)
        if row is None or row.tenant_id != ctx.job.tenant_id or row.deleted_at is not None:
            raise RenderError("link import record was deleted")
        attestation = validate_link_rights(
            rights_attested=row.rights_attested,
            rights_statement=row.rights_statement,
            attested_by=row.attested_by,
            license_basis=row.license_basis,
            attested_at=row.attested_at,
            attribution=row.attribution,
        )
        row.status = "running"
        plan = upload_api._plan(db, ctx.job.tenant_id)

    try:
        ctx.stage("validate", 0.05, "checking link policy and SSRF guard")
        parsed = validate_import_url(raw_url, check_dns=True)
        probe_name = filename_hint or "video.mp4"
        if "." not in probe_name:
            probe_name = f"{probe_name}.mp4"
        max_bytes = upload_api.max_bytes(plan, probe_name)
        max_seconds = upload_api.max_seconds(plan, probe_name)

        work = ctx.dir / "work"
        work.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="link-import-", dir=work) as tmp_str:
            tmp_dir = Path(tmp_str)
            ctx.stage("download", 0.15, f"importing from {parsed.platform}")
            adapter = select_adapter(parsed)
            downloaded = adapter.download(
                parsed,
                tmp_dir,
                max_bytes=max_bytes,
                max_seconds=max_seconds,
                attestation=attestation,
                filename_hint=filename_hint,
            )

            size = downloaded.path.stat().st_size
            if size <= 0:
                raise RenderError("the imported link returned an empty file")
            if size > max_bytes:
                raise RenderError(f"the imported file is {size} bytes; this plan accepts {max_bytes}")

            clean_name = ingest.clean_filename(downloaded.filename)
            try:
                ingest.check_extension(clean_name)
            except ingest.UploadRejected as exc:
                raise RenderError(f"unsupported media type: {exc}") from exc

            ctx.stage("verify", 0.65, "verifying container, streams, and digest")
            with session_scope() as db:
                upload = Upload(
                    tenant_id=ctx.job.tenant_id,
                    filename=clean_name,
                    size_bytes=size,
                    received_bytes=size,
                    status=UploadStatus.PENDING,
                )
                db.add(upload)
                db.flush()
                upload_id = upload.id

            part = ingest.part_path(ctx.settings.data_dir, ctx.job.tenant_id, upload_id)
            part.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(downloaded.path, part)

            with session_scope() as db:
                try:
                    upload_out = upload_api.complete_upload(upload_id, ctx.job.tenant_id, db)
                except Exception as exc:
                    detail = getattr(exc, "detail", None) or str(exc)
                    raise RenderError(f"imported media failed verification: {detail}") from exc

                project_id: uuid.UUID | None = None
                if create_project:
                    project = make_project(
                        db,
                        ctx.job.tenant_id,
                        ProjectCreate(
                            upload_id=upload_id,
                            name=(project_name or downloaded.source_title or clean_name)[:200],
                            folder=project_folder,
                        ),
                    )
                    project_id = project.id

                provenance = build_provenance_record(
                    platform=parsed.platform,
                    canonical_url=parsed.canonical_url,
                    attestation=attestation,
                    downloader=downloaded.downloader,
                    external_video_id=downloaded.external_video_id or parsed.external_video_id,
                    source_title=downloaded.source_title,
                    source_author=downloaded.source_author,
                    upload_id=upload_id,
                    sha256=upload_out.sha256,
                    size_bytes=upload_out.size_bytes,
                    duration_ms=upload_out.duration_ms,
                    drm_checked=downloaded.drm_checked,
                )

                row = db.get(LinkImport, link_import_id)
                if row is not None and row.tenant_id == ctx.job.tenant_id:
                    row.upload_id = upload_id
                    row.project_id = project_id
                    row.filename = clean_name
                    row.downloader = downloaded.downloader
                    row.external_video_id = downloaded.external_video_id or parsed.external_video_id
                    row.source_title = downloaded.source_title
                    row.source_author = downloaded.source_author
                    row.size_bytes = upload_out.size_bytes
                    row.duration_ms = upload_out.duration_ms
                    row.width = upload_out.width
                    row.height = upload_out.height
                    row.sha256 = upload_out.sha256
                    row.provenance = provenance
                    row.status = "succeeded"
                    row.error = None
                    row.completed_at = utcnow()

        # Persist provenance.json as a downloadable job artifact.
        prov_path = ctx.dir / "provenance.json"
        prov_path.write_text(json.dumps(provenance, indent=2, sort_keys=True), encoding="utf-8")
        storage.available_downloads(ctx.dir, only_existing=True)

        media_ms = int(upload_out.duration_ms or 0)
        return {
            "kind": "link_import",
            "link_import_id": str(link_import_id),
            "upload_id": str(upload_id),
            "project_id": str(project_id) if project_id else None,
            "platform": parsed.platform,
            "source_url": parsed.canonical_url,
            "filename": clean_name,
            "size_bytes": upload_out.size_bytes,
            "duration_ms": media_ms,
            "width": upload_out.width,
            "height": upload_out.height,
            "sha256": upload_out.sha256,
            "provenance": provenance,
            "usage": [meter.charge("media_minutes", meter.minutes(media_ms))],
        }
    except Exception as exc:
        _mark_link_import_failed(link_import_id, ctx.job.tenant_id, str(exc))
        if isinstance(exc, (LinkImportError, ProviderError)):
            raise RenderError(str(exc)) from exc
        raise
