"""Derive a measured pace, structure, and geometry profile from a reference video.

All fields on :class:`ReferenceProfile` are measured directly from the input media
(via ``ffprobe`` stream metadata and ``ffmpeg`` ``select=gt(scene,T),showinfo``
hard-cut detection) plus optional caption text and chapter metadata. No pace target
constants exist in this module.

Every persisted ``profile.json`` and temporary scratch directory is scoped strictly
under ``<data_dir>/tenants/<tenant_id>/intel/`` via :func:`tenant_intel_dir`.
Network fetches are disabled by default and sit behind :class:`ProfileMediaProvider`
with :class:`OfflineProfileMediaProvider` for offline/test execution and opt-in
:class:`HttpProfileMediaProvider` raising :class:`ProviderError` with ``retryable``
set appropriately.
"""

import itertools
import json
import math
import re
import shutil
import statistics
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlparse, urlsplit, urlunsplit

import httpx

from video_studio.config import Settings
from video_studio.intel.providers import open_tenant_api_key, safe_slug, tenant_intel_dir
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.providers import netguard
from video_studio.providers.base import ProviderError

FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"

#: Default subprocess timeout (seconds) for local ``ffprobe`` / ``ffmpeg`` invocations.
DEFAULT_FFMPEG_TIMEOUT_S: float = 120.0

#: Default ``ffmpeg`` ``select=gt(scene,T)`` scene-change score threshold in ``(0, 1]``.
#: Frames whose scene-change score exceeds ``T`` are recorded as hard cuts; ``0.30``
#: separates abrupt shot cuts from continuous camera/animation motion and may be
#: overridden per call via ``scene_threshold``.
DEFAULT_SCENE_THRESHOLD: float = 0.30

#: Default maximum download size (bytes) when opt-in HTTP media fetch is enabled.
DEFAULT_MAX_DOWNLOAD_BYTES: int = 250 * 1024 * 1024

_SHOWINFO_PTS_RE = re.compile(r"\[Parsed_showinfo[^\]]*\].*?\bpts_time:\s*([0-9]+(?:\.[0-9]+)?)")
_CUE_ARROW_RE = re.compile(r"\d{1,2}:\d{2}(?::\d{2})?[.,]\d{1,3}\s*-->\s*\d{1,2}:\d{2}")
_INLINE_TAG_RE = re.compile(r"<[^>]+>")


class ProfileMediaError(ValueError):
    """Raised when a local reference video is missing, unreadable, or lacks a valid video stream."""


@dataclass(frozen=True)
class ShotLengthDistribution:
    """Measured shot-length distribution (seconds) across contiguous shots of a video."""

    median: float
    mean: float
    p10: float
    p90: float
    count: int

    def to_dict(self) -> dict[str, float | int]:
        """Serialize to a JSON-compatible dictionary."""
        return {
            "median": self.median,
            "mean": self.mean,
            "p10": self.p10,
            "p90": self.p90,
            "count": self.count,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ShotLengthDistribution":
        """Reconstruct a :class:`ShotLengthDistribution` from a parsed JSON mapping."""
        return cls(
            median=float(data["median"]),
            mean=float(data["mean"]),
            p10=float(data["p10"]),
            p90=float(data["p90"]),
            count=int(data["count"]),
        )


@dataclass(frozen=True)
class VideoStreamProbe:
    """Measured geometry, duration, frame rate, audio presence, and container chapters from ``ffprobe``."""

    duration_s: float
    width: int
    height: int
    fps: float
    has_audio: bool = False
    chapters: tuple[float, ...] = ()


@dataclass(frozen=True)
class TemplatePaceTargets:
    """Pace and geometry targets derived exclusively from a measured :class:`ReferenceProfile`.

    Contains no hardcoded pace constants: every field is computed directly from the measured profile.
    """

    cuts_per_min: float
    median_shot_s: float
    p10_shot_s: float
    p90_shot_s: float
    wpm: float | None
    chapter_count: int | None
    median_chapter_s: float | None
    width: int
    height: int
    fps: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "cuts_per_min": self.cuts_per_min,
            "median_shot_s": self.median_shot_s,
            "p10_shot_s": self.p10_shot_s,
            "p90_shot_s": self.p90_shot_s,
            "wpm": self.wpm,
            "chapter_count": self.chapter_count,
            "median_chapter_s": self.median_chapter_s,
            "width": self.width,
            "height": self.height,
            "fps": self.fps,
        }


def derive_template_pace(profile: "ReferenceProfile") -> TemplatePaceTargets:
    """Derive a template's pace targets exclusively from a measured :class:`ReferenceProfile`."""
    median_chapter = float(statistics.median(profile.chapter_lengths_s)) if profile.chapter_lengths_s else None
    return TemplatePaceTargets(
        cuts_per_min=profile.cuts_per_min,
        median_shot_s=profile.shot_lengths.median,
        p10_shot_s=profile.shot_lengths.p10,
        p90_shot_s=profile.shot_lengths.p90,
        wpm=profile.wpm,
        chapter_count=profile.chapter_count,
        median_chapter_s=median_chapter,
        width=profile.width,
        height=profile.height,
        fps=profile.fps,
    )


@dataclass(frozen=True)
class ReferenceProfile:
    """Measured pace, structure, and geometry profile of a reference video.

    All fields come from direct measurement of the reference video, captions, and
    chapters. Optional caption and chapter metrics are ``None`` when those inputs
    were not supplied.
    """

    duration_s: float
    width: int
    height: int
    fps: float
    word_count: int | None
    wpm: float | None
    chapter_count: int | None
    chapter_lengths_s: tuple[float, ...] | None
    cut_times_s: tuple[float, ...]
    cuts_per_min: float
    shot_lengths: ShotLengthDistribution
    scene_threshold: float = DEFAULT_SCENE_THRESHOLD
    provenance: str | None = None

    def pace_targets(self) -> TemplatePaceTargets:
        """Return template pace targets derived strictly from this measured profile."""
        return derive_template_pace(self)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the profile to a JSON-ready dictionary."""
        return {
            "duration_s": self.duration_s,
            "width": self.width,
            "height": self.height,
            "fps": self.fps,
            "word_count": self.word_count,
            "wpm": self.wpm,
            "chapter_count": self.chapter_count,
            "chapter_lengths_s": list(self.chapter_lengths_s) if self.chapter_lengths_s is not None else None,
            "cut_times_s": list(self.cut_times_s),
            "cuts_per_min": self.cuts_per_min,
            "shot_lengths": self.shot_lengths.to_dict(),
            "scene_threshold": self.scene_threshold,
            **({"provenance": self.provenance} if self.provenance is not None else {}),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ReferenceProfile":
        """Reconstruct a :class:`ReferenceProfile` from a parsed JSON mapping."""
        raw_chapters = data.get("chapter_lengths_s")
        chapters_tuple = tuple(float(x) for x in raw_chapters) if isinstance(raw_chapters, list) else None
        raw_cuts = data.get("cut_times_s")
        if not isinstance(raw_cuts, list):
            raise ValueError("cut_times_s must be a list")
        raw_shots = data.get("shot_lengths")
        if not isinstance(raw_shots, Mapping):
            raise ValueError("shot_lengths must be a mapping")
        return cls(
            duration_s=float(data["duration_s"]),
            width=int(data["width"]),
            height=int(data["height"]),
            fps=float(data["fps"]),
            word_count=int(data["word_count"]) if data.get("word_count") is not None else None,
            wpm=float(data["wpm"]) if data.get("wpm") is not None else None,
            chapter_count=int(data["chapter_count"]) if data.get("chapter_count") is not None else None,
            chapter_lengths_s=chapters_tuple,
            cut_times_s=tuple(float(x) for x in raw_cuts),
            cuts_per_min=float(data["cuts_per_min"]),
            shot_lengths=ShotLengthDistribution.from_dict(raw_shots),
            scene_threshold=float(data.get("scene_threshold", DEFAULT_SCENE_THRESHOLD)),
            provenance=data.get("provenance"),
        )


@dataclass(frozen=True)
class FetchedProfileMedia:
    """Local reference video file and optional metadata staged inside a tenant scratch directory."""

    video_path: Path
    captions_text: str | None = None
    chapters: tuple[dict[str, Any], ...] | None = None
    provenance: str | None = None
    source: dict[str, Any] | None = None


@runtime_checkable
class ProfileMediaProvider(Protocol):
    """Fetches a reference video file into a tenant-scoped working directory for profiling."""

    name: str

    def fetch_profile_media(self, url: str, work_dir: Path) -> FetchedProfileMedia: ...


class OfflineProfileMediaProvider:
    """Offline provider that stages a caller-supplied local fixture video without network access."""

    name = "offline"

    def __init__(
        self,
        fixture_video_path: str | Path,
        *,
        captions_text: str | None = None,
        chapters: Sequence[Mapping[str, Any]] | None = None,
    ) -> None:
        self._fixture_video_path = Path(fixture_video_path)
        self._captions_text = captions_text
        self._chapters = tuple(dict(ch) for ch in chapters) if chapters is not None else None

    def fetch_profile_media(self, url: str, work_dir: Path) -> FetchedProfileMedia:
        cleaned = (url or "").strip()
        if not cleaned:
            raise ProviderError("reference media URL must not be empty", retryable=False)
        if not self._fixture_video_path.is_file():
            raise ProviderError(
                f"offline fixture video does not exist: {self._fixture_video_path}",
                retryable=False,
            )
        dest_dir = Path(work_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        suffix = self._fixture_video_path.suffix or ".mp4"
        dest = dest_dir / f"fixture{suffix}"
        shutil.copy2(self._fixture_video_path, dest)
        return FetchedProfileMedia(
            video_path=dest,
            captions_text=self._captions_text,
            chapters=self._chapters,
        )


class HttpProfileMediaProvider:
    """Opt-in HTTP fetcher for reference video URLs with rate-limit-aware :class:`ProviderError` handling.

    Network calls are disabled unless ``allow_network=True`` is explicitly passed. Optional
    per-tenant upstream credentials are opened with :func:`open_tenant_api_key` (never
    ``os.environ``). HTTP 429, 5xx, timeouts, and transport failures surface as
    ``ProviderError(..., retryable=True)``.
    """

    name = "http"

    def __init__(
        self,
        *,
        tenant_id: uuid.UUID,
        allow_network: bool = False,
        sealed_api_key: str | None = None,
        settings: Settings | None = None,
        client: httpx.Client | None = None,
        timeout_s: float = 30.0,
        max_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES,
        public_only: bool = False,
        checkpoint: Callable[[], None] | None = None,
    ) -> None:
        self.tenant_id = uuid.UUID(str(tenant_id))
        self.allow_network = allow_network
        self._sealed_api_key = sealed_api_key
        self._settings = settings
        self._client = client
        self.timeout_s = timeout_s
        self.max_bytes = max_bytes
        self.public_only = public_only
        self.checkpoint = checkpoint

    def _headers(self) -> dict[str, str]:
        if not self.allow_network:
            raise ProviderError(
                "network reference fetch is opt-in; pass allow_network=True or use OfflineProfileMediaProvider",
                retryable=False,
            )
        headers: dict[str, str] = {"User-Agent": "VideoStudioIntel/1.0"}
        if self._sealed_api_key is not None:
            token = open_tenant_api_key(self.tenant_id, self._sealed_api_key, settings=self._settings)
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def fetch_profile_media(self, url: str, work_dir: Path) -> FetchedProfileMedia:
        cleaned = (url or "").strip()
        try:
            parsed = urlsplit(cleaned)
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
        except ValueError:
            raise ProviderError("invalid HTTP(S) reference media URL", retryable=False) from None
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or "@" in parsed.netloc:
            raise ProviderError("provide an HTTP(S) reference media URL without embedded credentials", retryable=False)
        headers = self._headers()
        extensions: dict[str, Any] = {}
        if self.public_only:
            addresses = netguard.public_addresses(parsed.hostname, port)
            ip = addresses[0]
            address = f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}"
            cleaned = urlunsplit((parsed.scheme, address, parsed.path or "/", parsed.query, ""))
            headers["Host"] = parsed.netloc
            extensions["sni_hostname"] = parsed.hostname
        headers["Accept-Encoding"] = "identity"

        dest = Path(work_dir) / "reference.mp4"
        deadline = time.monotonic() + self.timeout_s
        try:
            with httpx.Client(trust_env=False) as default_client:
                client = self._client or default_client
                with client.stream(
                    "GET",
                    cleaned,
                    headers=headers,
                    extensions=extensions,
                    timeout=self.timeout_s,
                    follow_redirects=False,
                ) as resp:
                    self._save_response(resp, dest, deadline)
        except httpx.TimeoutException as exc:
            raise ProviderError(f"reference media download timed out: {exc}", retryable=True) from exc
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise ProviderError(f"reference media transport error: {exc}", retryable=True) from exc
        return FetchedProfileMedia(video_path=dest)

    def _save_response(self, resp: httpx.Response, dest: Path, deadline: float) -> None:
        status = resp.status_code
        if status == 429:
            retry_after = (resp.headers.get("retry-after") or "").strip()
            suffix = f" (Retry-After: {retry_after})" if retry_after else ""
            raise ProviderError(f"reference media upstream rate-limited with HTTP 429{suffix}", retryable=True)
        if status != 200:
            raise ProviderError(
                f"reference media upstream returned HTTP {status}",
                retryable=status >= 500,
            )
        content_type = resp.headers.get("content-type", "").split(";", 1)[0].lower()
        if content_type in {"text/html", "application/xhtml+xml"}:
            raise ProviderError("provide a direct media file URL", retryable=False)
        length = resp.headers.get("content-length", "")
        if length.isascii() and length.isdecimal() and (len(length) > 20 or int(length) > self.max_bytes):
            raise ProviderError("reference media exceeds max_bytes", retryable=False)
        dest.parent.mkdir(parents=True, exist_ok=True)
        written = 0
        try:
            if resp.headers.get("content-encoding", "identity").lower() != "identity":
                raise ProviderError("reference media must be served without content encoding", retryable=False)
            chunks = (resp.content,) if resp.is_stream_consumed else resp.iter_raw()
            with dest.open("wb") as stream:
                for chunk in chunks:
                    if self.checkpoint is not None:
                        self.checkpoint()
                    if time.monotonic() >= deadline:
                        raise ProviderError("reference media download timed out", retryable=True)
                    written += len(chunk)
                    if written > self.max_bytes:
                        raise ProviderError("reference media exceeds max_bytes", retryable=False)
                    stream.write(chunk)
            if written == 0:
                raise ProviderError("reference media upstream returned empty body", retryable=False)
        except BaseException:
            dest.unlink(missing_ok=True)
            raise


def _quantile_at(sorted_values: Sequence[float], q: float) -> float:
    idx = min(max(0, int(q * len(sorted_values))), len(sorted_values) - 1)
    return float(sorted_values[idx])


def _is_remote_url(raw: str) -> bool:
    parsed = urlparse(raw.strip())
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _require_local_video_file(video_path: str | Path) -> Path:
    path = Path(video_path)
    if not path.exists():
        raise ProfileMediaError(f"reference video file does not exist: {path}")
    if not path.is_file():
        raise ProfileMediaError(f"reference video path is not a regular file: {path}")
    if path.stat().st_size == 0:
        raise ProfileMediaError(f"reference video file is empty: {path}")
    return path.resolve()


def _run_media_cmd(
    executable_name: str,
    args: Sequence[str],
    *,
    timeout_s: float,
    checkpoint: Callable[[], None] | None = None,
) -> subprocess.CompletedProcess[str]:
    if timeout_s <= 0:
        raise ValueError("timeout_s must be positive")
    exe = shutil.which(executable_name)
    if exe is None:
        raise ProfileMediaError(f"{executable_name} not found on PATH")
    cmd = [exe, *args]
    try:
        proc = run_bounded(
            cmd,
            timeout=timeout_s,
            text=True,
            max_stderr_bytes=16 * 1024 * 1024,
            on_tick=checkpoint,
            tick_interval_s=1.0,
        )
    except subprocess.TimeoutExpired as exc:
        raise ProfileMediaError(f"{executable_name} timed out after {timeout_s}s") from exc
    except OutputLimitExceeded as exc:
        raise ProfileMediaError(f"{executable_name} output exceeded safety limit: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip()
        raise ProfileMediaError(f"{executable_name} failed ({proc.returncode}): {detail}")
    return proc


def _parse_duration_tag(raw_tag: Any) -> float | None:
    if not isinstance(raw_tag, str) or ":" not in raw_tag:
        return None
    parts = raw_tag.strip().split(":")
    if len(parts) != 3:
        return None
    try:
        return int(parts[0]) * 3600.0 + int(parts[1]) * 60.0 + float(parts[2])
    except ValueError:
        return None


def _extract_duration_s(video_stream: Mapping[str, Any], fmt: Mapping[str, Any]) -> float:
    for candidate in (video_stream.get("duration"), fmt.get("duration")):
        if candidate not in (None, "", "N/A"):
            try:
                val = float(candidate)
                if val > 0.0:
                    return val
            except (TypeError, ValueError):
                continue
    tags = video_stream.get("tags")
    if isinstance(tags, Mapping):
        for k, v in tags.items():
            if str(k).upper() == "DURATION":
                parsed = _parse_duration_tag(v)
                if parsed is not None and parsed > 0.0:
                    return parsed
    raise ProfileMediaError("no positive duration reported by ffprobe")


def _extract_fps(video_stream: Mapping[str, Any], duration_s: float) -> float:
    for key in ("avg_frame_rate", "r_frame_rate"):
        raw = str(video_stream.get(key) or "")
        if "/" in raw:
            num_str, _, den_str = raw.partition("/")
            try:
                num = float(num_str)
                den = float(den_str)
            except ValueError:
                continue
            if den > 0.0 and num > 0.0:
                return num / den
        elif raw not in ("", "N/A"):
            try:
                direct = float(raw)
                if direct > 0.0:
                    return direct
            except ValueError:
                continue

    nb_frames = video_stream.get("nb_frames")
    if nb_frames not in (None, "", "N/A") and duration_s > 0.0:
        try:
            frames = float(nb_frames)
            if frames > 0.0:
                return frames / duration_s
        except (TypeError, ValueError):
            pass
    raise ProfileMediaError("no positive frame rate reported by ffprobe")


def probe_video_stream(
    video_path: str | Path,
    *,
    timeout_s: float = DEFAULT_FFMPEG_TIMEOUT_S,
    demuxer: str | None = None,
    checkpoint: Callable[[], None] | None = None,
) -> VideoStreamProbe:
    """Measure ``duration_s``, ``width``, ``height``, ``fps``, audio, and chapters via ``ffprobe``."""
    resolved = _require_local_video_file(video_path)
    proc = _run_media_cmd(
        FFPROBE,
        [
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            "-print_format",
            "json",
            "-show_streams",
            "-show_format",
            "-show_chapters",
            *(["-f", demuxer] if demuxer else []),
            str(resolved),
        ],
        timeout_s=timeout_s,
        checkpoint=checkpoint,
    )
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise ProfileMediaError("ffprobe returned invalid JSON") from exc

    streams = payload.get("streams") if isinstance(payload, Mapping) else None
    if not isinstance(streams, list):
        raise ProfileMediaError("ffprobe output missing streams list")

    video_stream = next(
        (
            s
            for s in streams
            if isinstance(s, Mapping)
            and s.get("codec_type") == "video"
            and not (s.get("disposition") or {}).get("attached_pic")
        ),
        None,
    )
    if video_stream is None:
        raise ProfileMediaError(f"no video stream found in {resolved}")

    try:
        width = int(video_stream["width"])
        height = int(video_stream["height"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ProfileMediaError("video stream missing integer width/height") from exc
    if width <= 0 or height <= 0:
        raise ProfileMediaError(f"invalid video dimensions {width}x{height}")

    fmt = payload.get("format") if isinstance(payload.get("format"), Mapping) else {}
    duration_s = _extract_duration_s(video_stream, fmt)
    fps = _extract_fps(video_stream, duration_s)
    chapters: list[float] = []
    for chapter in payload.get("chapters", ()):
        try:
            start = float(chapter["start_time"])
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(start) and 0.0 <= start < duration_s:
            chapters.append(start)
    has_audio = any(isinstance(s, Mapping) and s.get("codec_type") == "audio" for s in streams)
    return VideoStreamProbe(duration_s, width, height, fps, has_audio, tuple(chapters))


def parse_showinfo_cut_times(stderr_text: str) -> tuple[float, ...]:
    """Extract sorted, deduplicated hard-cut timestamps (seconds) from ``ffmpeg`` ``showinfo`` output."""
    times: set[float] = set()
    for line in stderr_text.splitlines():
        match = _SHOWINFO_PTS_RE.search(line)
        if match:
            ts = float(match.group(1))
            if ts > 0.0:
                times.add(ts)
    return tuple(sorted(times))


def detect_hard_cuts(
    video_path: str | Path,
    *,
    scene_threshold: float = DEFAULT_SCENE_THRESHOLD,
    timeout_s: float = DEFAULT_FFMPEG_TIMEOUT_S,
    demuxer: str | None = None,
    max_seconds: float | None = None,
    checkpoint: Callable[[], None] | None = None,
) -> tuple[float, ...]:
    """Detect hard-cut timestamps (seconds) using ``ffmpeg`` ``select=gt(scene,T),showinfo``."""
    if not (0.0 < scene_threshold <= 1.0):
        raise ValueError("scene_threshold must be in (0, 1]")
    resolved = _require_local_video_file(video_path)
    vf_expr = f"select=gt(scene\\,{scene_threshold}),showinfo"
    proc = _run_media_cmd(
        FFMPEG,
        [
            "-nostdin",
            "-hide_banner",
            "-v",
            "info",
            "-protocol_whitelist",
            "file,pipe",
            *(["-f", demuxer] if demuxer else []),
            *(["-t", str(max_seconds)] if max_seconds is not None else []),
            "-i",
            str(resolved),
            "-vf",
            vf_expr,
            "-fps_mode",
            "vfr",
            "-an",
            "-f",
            "null",
            "-",
        ],
        timeout_s=timeout_s,
        checkpoint=checkpoint,
    )
    return parse_showinfo_cut_times(proc.stderr)


def compute_shot_lengths(duration_s: float, cut_times_s: Sequence[float]) -> ShotLengthDistribution:
    """Compute shot-length summary statistics over ``[0, duration_s]`` split at ``cut_times_s``."""
    if duration_s <= 0.0:
        raise ValueError("duration_s must be positive")
    interior_cuts = sorted({float(t) for t in cut_times_s if 0.0 < float(t) < duration_s})
    boundaries = [0.0, *interior_cuts, float(duration_s)]
    shots = [end - start for start, end in itertools.pairwise(boundaries) if end - start > 0.0]
    shots_sorted = sorted(shots)
    return ShotLengthDistribution(
        median=float(statistics.median(shots_sorted)),
        mean=float(statistics.fmean(shots_sorted)),
        p10=_quantile_at(shots_sorted, 0.10),
        p90=_quantile_at(shots_sorted, 0.90),
        count=len(shots_sorted),
    )


def count_caption_words(captions_text: str) -> int:
    """Count spoken words in plain transcript text, WebVTT (including inline tags), or SRT captions."""
    stripped = captions_text.strip()
    if not stripped:
        return 0
    is_timed_caption = stripped.startswith("WEBVTT") or bool(_CUE_ARROW_RE.search(stripped))
    if not is_timed_caption:
        return len(stripped.split())

    spoken_lines: list[str] = []
    for raw_line in stripped.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if (
            line.startswith(("WEBVTT", "Kind:", "Language:", "NOTE", "STYLE", "REGION"))
            or _CUE_ARROW_RE.search(line)
            or line.isdigit()
        ):
            continue
        cleaned = _INLINE_TAG_RE.sub("", line)
        cleaned = cleaned.replace("&nbsp;", " ").replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">").strip()
        if not cleaned:
            continue
        if spoken_lines and spoken_lines[-1] == cleaned:
            continue
        spoken_lines.append(cleaned)
    return len(" ".join(spoken_lines).split())


def compute_chapter_lengths(
    chapters: Sequence[Mapping[str, Any] | float | int],
    duration_s: float,
) -> tuple[float, ...]:
    """Compute per-chapter durations (seconds) from chapter mappings or start timestamps."""
    if duration_s <= 0.0:
        raise ValueError("duration_s must be positive")
    if not chapters:
        return ()

    explicit_lengths: list[float] = []
    starts_only: list[float] = []

    for entry in chapters:
        if isinstance(entry, int | float) and not isinstance(entry, bool):
            starts_only.append(float(entry))
            continue
        if not isinstance(entry, Mapping):
            raise ValueError(f"unsupported chapter entry: {entry!r}")

        direct_len = next(
            (entry[k] for k in ("length_s", "duration_s", "duration") if entry.get(k) is not None),
            None,
        )
        start_val = next(
            (entry[k] for k in ("start_time", "start_s", "start") if entry.get(k) is not None),
            None,
        )
        end_val = next(
            (entry[k] for k in ("end_time", "end_s", "end") if entry.get(k) is not None),
            None,
        )
        if direct_len is not None:
            length = float(direct_len)
            if length < 0.0:
                raise ValueError("chapter duration must be non-negative")
            explicit_lengths.append(length)
        elif start_val is not None and end_val is not None:
            length = float(end_val) - float(start_val)
            if length < 0.0:
                raise ValueError("chapter end_time must not precede start_time")
            explicit_lengths.append(length)
        elif start_val is not None:
            starts_only.append(float(start_val))
        else:
            raise ValueError(f"chapter mapping missing start/end or duration fields: {entry!r}")

    if explicit_lengths and starts_only:
        raise ValueError("cannot mix explicit-end chapters and start-only chapters")

    if explicit_lengths:
        return tuple(explicit_lengths)

    ordered = sorted(starts_only)
    if ordered[0] < 0.0 or ordered[-1] > duration_s:
        raise ValueError("chapter start timestamps must lie within [0, duration_s]")
    boundaries = [*ordered, float(duration_s)]
    return tuple(end - start for start, end in itertools.pairwise(boundaries))


def assemble_profile(
    *,
    duration_s: float,
    width: int,
    height: int,
    fps: float,
    cut_times_s: Sequence[float],
    scene_threshold: float = DEFAULT_SCENE_THRESHOLD,
    captions_text: str | None = None,
    chapters: Sequence[Mapping[str, Any] | float | int] | None = None,
    provenance: str | None = None,
) -> ReferenceProfile:
    """Pure calculation of a :class:`ReferenceProfile` from measured stream, cut, caption, and chapter data."""
    if duration_s <= 0.0:
        raise ValueError("duration_s must be positive")
    if width <= 0 or height <= 0:
        raise ValueError("width and height must be positive")
    if fps <= 0.0:
        raise ValueError("fps must be positive")
    if not (0.0 < scene_threshold <= 1.0):
        raise ValueError("scene_threshold must be in (0, 1]")

    interior_cuts = tuple(sorted({float(t) for t in cut_times_s if 0.0 < float(t) < duration_s}))
    minutes = duration_s / 60.0
    cuts_per_min = len(interior_cuts) / minutes
    shot_lengths = compute_shot_lengths(duration_s, interior_cuts)

    if captions_text is not None:
        words = count_caption_words(captions_text)
        wpm: float | None = words / minutes
        word_count: int | None = words
    else:
        word_count = None
        wpm = None

    if chapters is not None:
        lengths = compute_chapter_lengths(chapters, duration_s)
        chapter_count: int | None = len(lengths)
        chapter_lengths_s: tuple[float, ...] | None = lengths
    else:
        chapter_count = None
        chapter_lengths_s = None

    return ReferenceProfile(
        duration_s=float(duration_s),
        width=int(width),
        height=int(height),
        fps=float(fps),
        word_count=word_count,
        wpm=wpm,
        chapter_count=chapter_count,
        chapter_lengths_s=chapter_lengths_s,
        cut_times_s=interior_cuts,
        cuts_per_min=cuts_per_min,
        shot_lengths=shot_lengths,
        scene_threshold=float(scene_threshold),
        provenance=provenance,
    )


def profile_path(
    data_dir: Path,
    tenant_id: uuid.UUID,
    profile_id: str | None = None,
) -> Path:
    """Return the verified tenant-scoped ``profile.json`` path under ``<data_dir>/tenants/<tenant_id>/intel/``."""
    if profile_id is None:
        return tenant_intel_dir(data_dir, tenant_id, "profiles") / "profile.json"
    slug = safe_slug(profile_id, fallback="")
    if not slug:
        raise ValueError(f"invalid profile_id {profile_id!r}")
    return tenant_intel_dir(data_dir, tenant_id, "profiles", slug) / "profile.json"


def write_json(target: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write ``payload`` as strict JSON (no NaN/Infinity) to ``target``."""
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=target.parent,
        prefix=f".{target.name}.",
        delete_on_close=False,
    ) as stream:
        json.dump(payload, stream, indent=2, ensure_ascii=False, allow_nan=False)
        stream.close()
        Path(stream.name).replace(target)


def save_profile(
    data_dir: Path,
    tenant_id: uuid.UUID,
    profile: ReferenceProfile,
    *,
    profile_id: str | None = None,
) -> Path:
    """Persist ``profile`` as ``profile.json`` under the tenant's intel directory."""
    target = profile_path(data_dir, tenant_id, profile_id)
    write_json(target, profile.to_dict())
    return target


def delete_profile(
    data_dir: Path,
    tenant_id: uuid.UUID,
    profile_id: str | None = None,
) -> bool:
    """Delete a persisted ``profile.json`` for ``tenant_id``; returns True when removed."""
    target = profile_path(data_dir, tenant_id, profile_id)
    try:
        target.unlink()
        return True
    except FileNotFoundError:
        return False


def load_profile(
    data_dir: Path,
    tenant_id: uuid.UUID,
    profile_id: str | None = None,
) -> ReferenceProfile | None:
    """Load a persisted :class:`ReferenceProfile` for ``tenant_id``; returns ``None`` if absent or invalid."""
    target = profile_path(data_dir, tenant_id, profile_id)
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            return None
        return ReferenceProfile.from_dict(raw)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def build_profile(
    video_path: str | Path,
    *,
    captions_text: str | None = None,
    chapters: Sequence[Mapping[str, Any] | float | int] | None = None,
    tenant_id: uuid.UUID,
    data_dir: Path,
    scene_threshold: float = DEFAULT_SCENE_THRESHOLD,
    profile_id: str | None = None,
    media_provider: ProfileMediaProvider | None = None,
    timeout_s: float = DEFAULT_FFMPEG_TIMEOUT_S,
) -> ReferenceProfile:
    """Measure a reference video's pace, structure, and geometry profile and persist ``profile.json``.

    Parameters
    ----------
    video_path:
        Local video file path, or an ``http(s)://`` URL when an explicit ``media_provider`` is supplied.
    captions_text:
        Optional plain transcript, WebVTT, or SRT text used to measure ``word_count`` and ``wpm``.
    chapters:
        Optional chapter metadata mappings or start timestamps used to measure ``chapter_count``
        and ``chapter_lengths_s``.
    tenant_id:
        Owning tenant UUID; all scratch files and persisted ``profile.json`` live inside
        ``<data_dir>/tenants/<tenant_id>/intel/``.
    data_dir:
        Root data directory containing per-tenant storage trees.
    scene_threshold:
        ``ffmpeg`` ``select=gt(scene,T)`` hard-cut score threshold in ``(0, 1]``
        (defaults to :data:`DEFAULT_SCENE_THRESHOLD`, ``0.30``).
    profile_id:
        Optional slug scoping ``profile.json`` under ``intel/profiles/<slug>/profile.json`` when
        a tenant maintains multiple template profiles.
    media_provider:
        Optional :class:`ProfileMediaProvider` used only when ``video_path`` is a remote URL.
    timeout_s:
        Timeout in seconds applied to each ``ffprobe`` and ``ffmpeg`` invocation.
    """
    if not (0.0 < scene_threshold <= 1.0):
        raise ValueError("scene_threshold must be in (0, 1]")
    # Validate tenant path parameters upfront before running external media tools.
    _ = profile_path(data_dir, tenant_id, profile_id)

    eff_captions = captions_text
    eff_chapters = chapters
    provenance: str | None = None

    if isinstance(video_path, str) and _is_remote_url(video_path):
        if media_provider is None:
            raise ProviderError(
                "remote reference URL requires an explicit media_provider "
                "(OfflineProfileMediaProvider or opt-in HttpProfileMediaProvider)",
                retryable=False,
            )
        from video_studio.intel.reference_download import YtDlpReferenceMediaProvider, cleanup_work

        is_platform = isinstance(media_provider, YtDlpReferenceMediaProvider)
        scratch_parent = tenant_intel_dir(data_dir, tenant_id, "reference-work" if is_platform else "scratch")
        scratch_parent.mkdir(parents=True, exist_ok=True)
        work_dir = Path(tempfile.mkdtemp(prefix="profile_", dir=scratch_parent))
        analysis_ok = False
        try:
            fetched = media_provider.fetch_profile_media(video_path, work_dir)
            provenance = fetched.provenance
            if eff_captions is None and fetched.captions_text is not None:
                eff_captions = fetched.captions_text
            if eff_chapters is None and fetched.chapters is not None:
                eff_chapters = fetched.chapters
            probed = probe_video_stream(fetched.video_path, timeout_s=timeout_s)
            cuts = detect_hard_cuts(
                fetched.video_path,
                scene_threshold=scene_threshold,
                timeout_s=timeout_s,
            )
            analysis_ok = True
        finally:
            if is_platform:
                cleanup_work(work_dir, analysis_ok=analysis_ok)
            else:
                shutil.rmtree(work_dir, ignore_errors=True)
    else:
        probed = probe_video_stream(video_path, timeout_s=timeout_s)
        cuts = detect_hard_cuts(
            video_path,
            scene_threshold=scene_threshold,
            timeout_s=timeout_s,
        )

    if eff_chapters is None and probed.chapters:
        eff_chapters = probed.chapters

    profile = assemble_profile(
        duration_s=probed.duration_s,
        width=probed.width,
        height=probed.height,
        fps=probed.fps,
        cut_times_s=cuts,
        scene_threshold=scene_threshold,
        captions_text=eff_captions,
        chapters=eff_chapters,
        provenance=provenance,
    )
    save_profile(data_dir, tenant_id, profile, profile_id=profile_id)
    return profile
