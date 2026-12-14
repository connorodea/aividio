"""Opt-in, analysis-only downloads from public video pages.

Uses ``video_studio.proc.run_bounded`` (process-group isolation, bounded stdout/stderr pipes,
Linux CPU caps via ``prlimit``/launcher, thread-safe process isolation) and strict host allow-lists,
duration/size/480p caps, atomic daily tenant quotas, takedown blocklist, and audit logging.
"""

import fcntl
import json
import math
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit
from uuid import UUID

from video_studio.config import Settings
from video_studio.db import utcnow
from video_studio.intel.profile import FetchedProfileMedia, write_json
from video_studio.intel.providers import tenant_intel_dir
from video_studio.observability import audit
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.providers.base import ProviderError
from video_studio.timeline import REFERENCE_ANALYSIS_ONLY

PLATFORM_DOMAINS = (
    "youtube.com",
    "youtube-nocookie.com",
    "youtu.be",
    "googlevideo.com",
    "tiktok.com",
    "tiktokcdn.com",
    "instagram.com",
    "instagr.am",
    "cdninstagram.com",
)
ALLOWED_HOSTS = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "youtu.be",
        "tiktok.com",
        "www.tiktok.com",
        "instagram.com",
        "www.instagram.com",
    }
)
DISABLED_MESSAGE = (
    "Platform page downloads are unavailable. Use inspect_reference_video for YouTube metadata, "
    "a ready upload, a direct media URL, or paste a transcript for analyze_reference_format."
)
_FORMAT = "bv*[height<=480]+ba/b[height<=480]/b"
_RECEIPT = ".download.json"
_INFO = ".video.json"
_RETRYABLE = re.compile(
    r"\b(?:HTTP Error (?:429|5\d\d)|too many requests|timed? out|connection (?:reset|refused|aborted)|"
    r"temporary failure in name resolution|name or service not known|network is unreachable|"
    r"nodename nor servname provided|getaddrinfo failed|remote end closed connection|incomplete read)\b",
    re.IGNORECASE,
)
_VIDEO_ID = re.compile(r"[\w-]{1,100}", re.ASCII)


class ReferenceDownloadError(ProviderError):
    """A safe-to-display reference download error."""


def is_platform_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").rstrip(".")
    return any(host == domain or host.endswith("." + domain) for domain in PLATFORM_DOMAINS)


def page_url(url: str) -> str:
    """Validate an allow-listed public page and keep only its video identifier."""
    try:
        parsed = urlsplit(url)
        default_port = 443 if parsed.scheme == "https" else 80
        if (
            parsed.scheme not in {"https", "http"}
            or parsed.hostname not in ALLOWED_HOSTS
            or parsed.port not in {None, default_port}
            or "@" in parsed.netloc
            or any(c.isspace() for c in url)
        ):
            raise ValueError
    except ValueError:
        raise ReferenceDownloadError("This reference page host is not allowed", retryable=False) from None

    host = parsed.hostname
    path = parsed.path.rstrip("/")
    parts = path.split("/")
    if host in {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}:
        if host == "youtu.be" and len(parts) == 2:
            video_id = parts[-1]
        elif path == "/watch":
            video_id = parse_qs(parsed.query).get("v", [""])[0]
        elif len(parts) == 3 and parts[1] in {"shorts", "live", "embed", "v"}:
            video_id = parts[-1]
        else:
            video_id = ""
        if _VIDEO_ID.fullmatch(video_id):
            return urlunsplit(("https", "www.youtube.com", "/watch", urlencode({"v": video_id}), ""))
    elif host in {"tiktok.com", "www.tiktok.com"}:
        if re.fullmatch(r"/(?:@[\w.-]+/video|share/video|embed)/[0-9]+", path, re.ASCII):
            return f"https://www.tiktok.com{path}"
    elif re.fullmatch(r"/(?:[\w.]+/)?(?:p|tv|reels?)/[\w-]+", path, re.ASCII):
        return f"https://www.instagram.com{path}/"
    raise ReferenceDownloadError("Provide the public page URL for one reference video", retryable=False)


def validate_page(settings: Settings, url: str) -> str:
    if not settings.reference_downloads:
        raise ReferenceDownloadError(DISABLED_MESSAGE, retryable=False)
    return page_url(url)


@contextmanager
def _lock(path: Path, *, shared: bool = False) -> Iterator[None]:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
            yield
    except OSError:
        raise ReferenceDownloadError("Reference download storage is unavailable", retryable=False) from None


def _quota_path(settings: Settings, tenant_id: UUID) -> Path:
    return tenant_intel_dir(settings.data_dir, tenant_id, "reference-quota", f"{utcnow().date().isoformat()}.json")


def _check_quota(settings: Settings, path: Path, *, reserve: bool = False) -> None:
    with _lock(path, shared=not reserve):
        try:
            count = json.loads(path.read_bytes())["downloads"]
            if type(count) is not int or count < 0:
                raise ValueError
        except FileNotFoundError:
            count = 0
        except (KeyError, TypeError, ValueError):
            raise ReferenceDownloadError("Reference download quota is unavailable", retryable=False) from None
        if count >= settings.reference_daily_downloads:
            raise ReferenceDownloadError(
                "Daily reference download limit reached (resets at midnight UTC)", retryable=False
            )
        if reserve:
            write_json(path, {"downloads": count + 1})


def blocklist_entry(value: str) -> str:
    if "://" in value:
        return page_url(value)
    if re.fullmatch(r"[\w@.-]{1,200}", value, re.ASCII):
        return value
    raise ReferenceDownloadError("Provide a channel ID or an allowed reference video URL", retryable=False)


@contextmanager
def blocklist(settings: Settings, *, shared: bool = True) -> Iterator[set[str]]:
    """Read the server-wide blocklist, serializing any operator edit."""
    path = settings.data_dir / "reference-blocklist.json"
    with _lock(path, shared=shared):
        try:
            values = json.loads(path.read_bytes())["entries"]
            if not isinstance(values, list) or not all(isinstance(entry, str) for entry in values):
                raise ValueError
            entries = set(values)
        except FileNotFoundError:
            entries = set()
        except (KeyError, TypeError, ValueError):
            raise ReferenceDownloadError("Reference blocklist is unavailable", retryable=False) from None
        yield entries
        if not shared:
            write_json(path, {"entries": sorted(entries)})


def matches_blocklist(entries: set[str], source: dict) -> bool:
    if not entries.isdisjoint(source.get(field) for field in ("channel_id", "uploader_id")):
        return True
    blocked_urls = {_video_key(entry) for entry in entries if "://" in entry}
    return any(_video_key(url) in blocked_urls for field in ("url", "canonical_url") if (url := source.get(field)))


def _video_key(url: str) -> str:
    """Use a common identity for platform URLs that name the same video."""
    parsed = urlsplit(url)
    parts = parsed.path.rstrip("/").split("/")
    if parsed.hostname == "www.tiktok.com":
        return f"tiktok:{parts[-1]}"
    if parsed.hostname == "www.instagram.com":
        return f"instagram:{parts[-1]}"
    return url


def check_blocklist(entries: set[str], source: dict) -> None:
    if matches_blocklist(entries, source):
        raise ReferenceDownloadError("This reference is blocked by a rights-holder request", retryable=False)


def _media_bytes(work: Path) -> int:
    total = 0
    for path in work.glob("media.*"):
        # yt-dlp may rename a fragment while the parent checks the cap.
        with suppress(FileNotFoundError):
            total += path.stat().st_size
    return total


def cleanup_work(work: Path, *, abandoned: bool = False, analysis_ok: bool = True) -> None:
    """Delete scratch before logging deletion. A surviving receipt lets maintenance audit a dead worker."""
    try:
        receipt = json.loads((work / _RECEIPT).read_bytes())
    except (FileNotFoundError, ValueError):
        receipt = None
    if receipt is not None:
        if abandoned or not receipt.get("finished_at"):
            receipt["bytes"] = max(receipt["bytes"], _media_bytes(work))
            receipt["outcome"] = "abandoned" if abandoned else "failed"
        elif receipt["outcome"] == "succeeded" and not analysis_ok:
            receipt["outcome"] = "analysis_failed"
    shutil.rmtree(work)
    if receipt is not None:
        receipt["deleted_at"] = utcnow().isoformat()
        audit("reference.download", **receipt)


def _run(
    args: list[str],
    work: Path,
    *,
    timeout_s: float,
    checkpoint: Callable[[], None],
    max_bytes: int | None = None,
) -> str:
    command = [
        sys.executable,
        "-I",
        "-m",
        "yt_dlp",
        "--ignore-config",
        "--no-plugin-dirs",
        "--no-cache-dir",
        "--proxy",
        "",
        "--no-playlist",
        "--socket-timeout",
        "20",
        "--retries",
        "0",
        "--fragment-retries",
        "0",
        "--extractor-retries",
        "0",
        "--no-progress",
        *args,
    ]
    # The child has no access to application tokens via its environment or user downloader configuration.
    env = {"PATH": os.defpath + os.pathsep + os.environ.get("PATH", ""), "HOME": str(work)}

    def _tick() -> None:
        checkpoint()
        if max_bytes is not None and _media_bytes(work) > max_bytes:
            raise ReferenceDownloadError("Reference video exceeds the download size limit", retryable=False)

    try:
        proc = run_bounded(
            command,
            timeout=timeout_s,
            env=env,
            cwd=work,
            text=True,
            on_tick=_tick,
            tick_interval_s=0.25,
        )
    except subprocess.TimeoutExpired:
        raise ReferenceDownloadError("Reference download timed out", retryable=True) from None
    except OutputLimitExceeded:
        raise ReferenceDownloadError("Reference downloader output exceeded safety limit", retryable=False) from None
    except OSError:
        raise ReferenceDownloadError("The reference downloader could not run", retryable=False) from None

    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    if proc.returncode != 0:
        if "No module named yt_dlp" in stderr:
            raise ReferenceDownloadError("Reference downloads require the server's reference extra", retryable=False)
        if _RETRYABLE.search(stderr):
            raise ReferenceDownloadError("Reference platform is temporarily unavailable; retry later", retryable=True)
        if "larger than max-filesize" in stdout or "larger than max-filesize" in stderr:
            raise ReferenceDownloadError("Reference video exceeds the download size limit", retryable=False)
        raise ReferenceDownloadError("The reference platform could not provide this public video", retryable=False)
    return stdout


def _metadata(raw: str, settings: Settings) -> dict:
    try:
        info = json.loads(raw)
        duration = info["duration"]
        if (
            info.get("_type", "video") != "video"
            or "entries" in info
            or info.get("live_status") in {"is_live", "is_upcoming"}
            or info.get("availability") in {"private", "premium_only", "subscriber_only", "needs_auth"}
            or type(duration) not in (float, int)
            or not math.isfinite(duration)
            or duration <= 0
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError, OverflowError):
        raise ReferenceDownloadError(
            "Provide one public, recorded video with a known duration", retryable=False
        ) from None
    if duration > settings.reference_max_seconds:
        raise ReferenceDownloadError(
            f"Reference videos must be no longer than {settings.reference_max_seconds} seconds", retryable=False
        )
    return info


def _source(url: str, info: dict) -> dict:
    source: dict[str, object] = {"url": url}
    canonical = info.get("webpage_url")
    if isinstance(canonical, str):
        with suppress(ReferenceDownloadError):
            source["canonical_url"] = page_url(canonical)
    for field in ("title", "channel", "channel_id", "uploader_id"):
        if isinstance(value := info.get(field), str):
            source[field] = value[:300]
    return source


def _limit_formats(info: dict) -> None:
    """Enforce the height cap even for the requested unqualified fallback format."""
    formats = info.get("formats") or [info.copy()]
    eligible = [
        fmt
        for fmt in formats
        if isinstance(fmt, dict)
        and (fmt.get("vcodec") == "none" or (type(fmt.get("height")) in (float, int) and 0 < fmt["height"] <= 480))
    ]
    if not any(fmt.get("vcodec") != "none" for fmt in eligible):
        raise ReferenceDownloadError("This reference has no video format at or below 480p", retryable=False)
    info["formats"] = eligible


class YtDlpReferenceMediaProvider:
    """Stage one public video in a job's private work directory."""

    name = "yt-dlp"

    def __init__(self, *, tenant_id: UUID, settings: Settings, checkpoint: Callable[[], None] = lambda: None) -> None:
        self.tenant_id = tenant_id
        self.settings = settings
        self.checkpoint = checkpoint

    def fetch_profile_media(self, url: str, work_dir: Path) -> FetchedProfileMedia:
        try:
            return self._fetch(url, work_dir)
        except OSError:
            raise ReferenceDownloadError("Reference download storage is unavailable", retryable=False) from None

    def _fetch(self, url: str, work_dir: Path) -> FetchedProfileMedia:
        url = validate_page(self.settings, url)
        work = work_dir.resolve()
        with blocklist(self.settings) as entries:
            check_blocklist(entries, {"url": url})
        _check_quota(self.settings, _quota_path(self.settings, self.tenant_id))
        info = _metadata(
            _run(
                [
                    "--dump-single-json",
                    "--flat-playlist",
                    "--playlist-items",
                    "1",
                    "--use-extractors",
                    "youtube,tiktok,instagram,end",
                    "--",
                    url,
                ],
                work,
                timeout_s=90,
                checkpoint=self.checkpoint,
            ),
            self.settings,
        )
        source = _source(url, info)
        with blocklist(self.settings) as entries:
            check_blocklist(entries, source)
            _limit_formats(info)
            # Use the checked video metadata for the download. Removing webpage_url disables yt-dlp's
            # automatic fallback to re-extracting the page when an info-file download fails.
            info.pop("webpage_url", None)
            write_json(work / _INFO, info)
            _check_quota(self.settings, _quota_path(self.settings, self.tenant_id), reserve=True)
        receipt: dict[str, object] = {
            "tenant": str(self.tenant_id),
            # Audit URLs use a path-based YouTube alias so the public video ID survives query redaction.
            "url": url.replace("https://www.youtube.com/watch?v=", "https://youtu.be/", 1),
            "bytes": 0,
            "started_at": utcnow().isoformat(),
            "finished_at": None,
            "deleted_at": None,
            "outcome": "failed",
        }
        write_json(work / _RECEIPT, receipt)
        try:
            dest = self._download(work)
            receipt["outcome"] = "succeeded"
            source["downloaded_at"] = utcnow().isoformat()
            chapters = info.get("chapters")
            return FetchedProfileMedia(
                dest,
                chapters=tuple(ch for ch in chapters if isinstance(ch, dict)) if isinstance(chapters, list) else None,
                provenance=REFERENCE_ANALYSIS_ONLY,
                source=source,
            )
        finally:
            receipt["finished_at"] = utcnow().isoformat()
            receipt["bytes"] = _media_bytes(work)
            write_json(work / _RECEIPT, receipt)
            (work / _INFO).unlink(missing_ok=True)

    def _download(self, work: Path) -> Path:
        cap = self.settings.reference_max_bytes
        result = _run(
            [
                "--load-info-json",
                str(work / _INFO),
                "--format",
                _FORMAT,
                "--max-filesize",
                str(cap),
                "--no-simulate",
                "--print",
                "after_move:filepath",
                "--output",
                str(work / "media.%(ext)s"),
            ],
            work,
            timeout_s=900,
            checkpoint=self.checkpoint,
            max_bytes=cap,
        )
        path = Path(result.strip())
        if (
            path.parent != work
            or not re.fullmatch(r"media\.[a-zA-Z0-9]+", path.name)
            or path.is_symlink()
            or not path.is_file()
            or not path.stat().st_size
        ):
            raise ReferenceDownloadError(
                "The platform did not provide a usable video within the size limit", retryable=False
            )
        if _media_bytes(work) > cap:
            raise ReferenceDownloadError("Reference video exceeds the download size limit", retryable=False)
        return path
