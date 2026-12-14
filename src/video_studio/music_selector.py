"""Genre-aware background music selector with local scan, rights-checked catalog cache, and ambient fallback (G72)."""

from __future__ import annotations

import hashlib
import logging
import math
import os
import random
import struct
import tempfile
import wave
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from video_studio import ingest
from video_studio.audio import SAMPLE_RATE
from video_studio.path_guard import (
    PathGuardError,
    reject_symlink_target,
    require_regular_file,
    require_safe_dir_under,
    require_safe_filename,
    require_safe_slug,
)
from video_studio.providers import netguard
from video_studio.providers.base import ProviderError
from video_studio.timeline import Provenance

log = logging.getLogger(__name__)

MUSIC_EXTENSIONS = frozenset({".mp3", ".wav", ".ogg", ".m4a", ".aac", ".flac"})
MAX_MUSIC_DOWNLOAD_BYTES = 50 * 1024 * 1024
DEFAULT_GENRE = "ambient"


@dataclass(frozen=True)
class MusicTrack:
    name: str
    genre: str
    url: str
    filename: str
    license: str = "Pixabay Content License"
    commercial_use: bool = True
    attribution: str | None = None


@dataclass(frozen=True)
class SelectedMusic:
    path: Path
    source: str  # "local" | "cache" | "catalog_download" | "procedural"
    genre: str
    track_name: str
    license: str
    cached: bool
    provenance: Provenance

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "source": self.source,
            "genre": self.genre,
            "track_name": self.track_name,
            "license": self.license,
            "cached": self.cached,
            "provenance": self.provenance.model_dump(mode="json"),
        }


# Commercial-cleared royalty-free catalog entries (Pixabay Content License).
GENRE_CATALOG: dict[str, tuple[MusicTrack, ...]] = {
    "ambient": (
        MusicTrack(
            name="ambient-calm-atmosphere",
            genre="ambient",
            url="https://cdn.pixabay.com/audio/2024/11/28/audio_3a4b7e2f77.mp3",
            filename="ambient_calm_atmosphere.mp3",
        ),
        MusicTrack(
            name="documentary-atmosphere",
            genre="ambient",
            url="https://cdn.pixabay.com/audio/2024/02/14/audio_8747098e0c.mp3",
            filename="documentary_atmosphere.mp3",
        ),
    ),
    "cinematic": (
        MusicTrack(
            name="cinematic-ambient",
            genre="cinematic",
            url="https://cdn.pixabay.com/audio/2024/05/16/audio_16e08667b3.mp3",
            filename="cinematic_ambient.mp3",
        ),
    ),
    "lofi": (
        MusicTrack(
            name="lofi-chill-medium-version",
            genre="lofi",
            url="https://cdn.pixabay.com/audio/2024/09/10/audio_6e1cbe51b5.mp3",
            filename="lofi_chill_medium.mp3",
        ),
    ),
    "electronic": (
        MusicTrack(
            name="electronic-future-beats",
            genre="electronic",
            url="https://cdn.pixabay.com/audio/2023/10/24/audio_3f8a57e990.mp3",
            filename="electronic_future_beats.mp3",
        ),
    ),
}


def _synthesize_ambient_bed(dest: Path, *, genre: str, duration_s: float = 15.0) -> Path:
    """Deterministic Apache-2.0 ambient chord bed fallback when no local or downloaded track is available."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    chord_by_genre = {
        "ambient": (220.0, 277.18, 329.63),
        "cinematic": (196.0, 246.94, 293.66),
        "lofi": (261.63, 329.63, 392.00),
        "electronic": (246.94, 311.13, 369.99),
    }
    freqs = chord_by_genre.get(genre, chord_by_genre["ambient"])
    n_samples = max(SAMPLE_RATE, int(round(max(1.0, duration_s) * SAMPLE_RATE)))
    frames = bytearray()
    for i in range(n_samples):
        t = i / SAMPLE_RATE
        lfo = 0.75 + 0.25 * math.sin(2.0 * math.pi * 0.15 * t)
        val = sum(math.sin(2.0 * math.pi * f * t) for f in freqs) / len(freqs)
        pcm = int(max(-32767, min(32767, val * lfo * 4500)))
        frames.extend(struct.pack("<h", pcm))
    tmp = dest.with_name(f".{dest.stem}.{os.getpid()}.wav")
    try:
        with wave.open(str(tmp), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(SAMPLE_RATE)
            wf.writeframes(bytes(frames))
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    return dest


class MusicSelector:
    """Selects a local track, cached/downloaded genre fallback, or procedural ambient bed."""

    def __init__(
        self,
        cache_dir: Path,
        *,
        catalog: dict[str, tuple[MusicTrack, ...]] | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        self._cache_dir = Path(cache_dir)
        self._catalog = catalog if catalog is not None else GENRE_CATALOG
        self._client = client

    def _rng(self, seed: str | None) -> random.Random:
        if seed is None:
            return random.Random(0)  # noqa: S311
        digest = int.from_bytes(hashlib.sha256(seed.encode("utf-8")).digest()[:8], "big")
        return random.Random(digest)  # noqa: S311

    def _find_local_tracks(self, local_dirs: Sequence[Path], genre: str) -> list[Path]:
        genre_matches: list[Path] = []
        general: list[Path] = []
        for raw_dir in local_dirs:
            base = Path(raw_dir)
            if base.is_symlink() or not base.is_dir():
                continue
            base_res = base.resolve()
            # Prefer a genre subdirectory first (e.g., music/lofi/*.mp3).
            sub = base / genre
            if not sub.is_symlink() and sub.is_dir():
                try:
                    sub_res = require_safe_dir_under(base_res, sub, label="music genre directory")
                except PathGuardError:
                    sub_res = None
                if sub_res is not None:
                    for item in sorted(sub_res.iterdir()):
                        if item.suffix.lower() not in MUSIC_EXTENSIONS:
                            continue
                        try:
                            checked = require_regular_file(item, allowed_root=base_res, label="local music track")
                        except PathGuardError:
                            continue
                        genre_matches.append(checked)
            for item in sorted(base_res.iterdir()):
                if item.suffix.lower() not in MUSIC_EXTENSIONS:
                    continue
                try:
                    checked = require_regular_file(item, allowed_root=base_res, label="local music track")
                except PathGuardError:
                    continue
                if genre in checked.stem.lower():
                    genre_matches.append(checked)
                else:
                    general.append(checked)
        return genre_matches or general

    def select(
        self,
        genre: str | None = None,
        *,
        local_dirs: Sequence[Path] = (),
        work_dir: Path | None = None,
        seed: str | None = None,
        allow_download: bool = True,
        allow_procedural_fallback: bool = True,
        duration_s: float = 15.0,
    ) -> SelectedMusic | None:
        """Select a background music track: local -> cache -> rights-checked catalog -> procedural."""
        raw_genre = DEFAULT_GENRE if genre is None or not str(genre).strip() else str(genre)
        norm_genre = require_safe_slug(raw_genre, label="music genre")
        rng = self._rng(seed)

        # 1. Local directory tracks.
        local = self._find_local_tracks(local_dirs, norm_genre)
        if local:
            chosen = rng.choice(local)
            return SelectedMusic(
                path=chosen,
                source="local",
                genre=norm_genre,
                track_name=chosen.stem,
                license="local-library",
                cached=True,
                provenance=Provenance(source="local", license="local-library", url=None, author=None),
            )

        # 2. Rights-checked catalog cache or download.
        tracks = list(self._catalog.get(norm_genre) or self._catalog.get(DEFAULT_GENRE) or ())
        licensed_tracks = [t for t in tracks if t.commercial_use]
        if licensed_tracks:
            rng.shuffle(licensed_tracks)
            # First check cache across all candidate tracks in this genre.
            for track in licensed_tracks:
                try:
                    safe_name = require_safe_filename(track.filename, label="music cache filename")
                except PathGuardError:
                    continue
                for root in (self._cache_dir, (Path(work_dir) / "music") if work_dir else None):
                    if root is None or root.is_symlink() or not root.is_dir():
                        continue
                    try:
                        cached = require_regular_file(
                            root / safe_name,
                            allowed_root=root,
                            max_bytes=MAX_MUSIC_DOWNLOAD_BYTES,
                            label="cached music track",
                        )
                    except PathGuardError:
                        continue
                    try:
                        ingest.sniff_audio(cached)
                    except ingest.UploadRejected:
                        continue
                    return SelectedMusic(
                        path=cached,
                        source="cache",
                        genre=track.genre,
                        track_name=track.name,
                        license=track.license,
                        cached=True,
                        provenance=Provenance(
                            source="pixabay",
                            license=track.license,
                            url=track.url,
                            author=track.attribution,
                        ),
                    )
            # Download on cache miss when permitted.
            if allow_download:
                if self._cache_dir.is_symlink():
                    raise PathGuardError("music cache_dir must not be a symlink")
                self._cache_dir.mkdir(parents=True, exist_ok=True)
                for track in licensed_tracks:
                    try:
                        safe_name = require_safe_filename(track.filename, label="music cache filename")
                        dest = reject_symlink_target(
                            self._cache_dir / safe_name,
                            allowed_root=self._cache_dir,
                            label="music cache destination",
                        )
                    except PathGuardError:
                        continue
                    downloaded = self._download_track(track, dest)
                    if downloaded is not None:
                        return SelectedMusic(
                            path=downloaded,
                            source="catalog_download",
                            genre=track.genre,
                            track_name=track.name,
                            license=track.license,
                            cached=False,
                            provenance=Provenance(
                                source="pixabay",
                                license=track.license,
                                url=track.url,
                                author=track.attribution,
                            ),
                        )

        # 3. Deterministic procedural fallback bed.
        if allow_procedural_fallback:
            dest_root = Path(work_dir) / "music" if work_dir is not None else self._cache_dir
            if dest_root.is_symlink():
                raise PathGuardError("music output directory must not be a symlink")
            dest_root.mkdir(parents=True, exist_ok=True)
            bed_target = reject_symlink_target(
                dest_root / f"procedural_{norm_genre}.wav",
                allowed_root=dest_root,
                label="procedural music bed",
            )
            bed = _synthesize_ambient_bed(bed_target, genre=norm_genre, duration_s=duration_s)
            return SelectedMusic(
                path=bed,
                source="procedural",
                genre=norm_genre,
                track_name=f"procedural-{norm_genre}",
                license="Apache-2.0 (synthesized)",
                cached=False,
                provenance=Provenance(source="procedural", license="Apache-2.0 (synthesized)", url=None, author=None),
            )
        return None

    def _download_track(self, track: MusicTrack, dest: Path) -> Path | None:
        if not track.commercial_use:
            log.warning("music_selector: skipping non-commercial track %s", track.name)
            return None

        def _validate_audio(tmp: Path) -> None:
            try:
                ingest.sniff_audio(tmp)
            except ingest.UploadRejected as exc:
                raise ProviderError(
                    f"music_selector: downloaded {track.name} failed audio magic check: {exc}",
                    retryable=False,
                ) from exc

        try:
            return netguard.download_public_https_to_file(
                track.url,
                dest,
                max_bytes=MAX_MUSIC_DOWNLOAD_BYTES,
                client=self._client,
                timeout=httpx.Timeout(120.0, connect=10.0),
                label=f"music download ({track.name})",
                validator=_validate_audio,
            )
        except ProviderError as exc:
            log.warning("music_selector: %s", exc)
            return None
