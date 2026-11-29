"""Job-local PNGs rendered from pre-written doodle scenes."""

import contextlib
import fcntl
import json
from collections.abc import Callable, Mapping
from pathlib import Path

from video_studio.graphics.render import GraphicsRenderError
from video_studio.illustrate.build import _doodle_kit, compose_scene, scene_digest
from video_studio.illustrate.character import CharacterSheet, check_fragment
from video_studio.illustrate.raster import MAX_PNG_BYTES, rasterize_svg, valid_png
from video_studio.illustrate.sanitize import UnsafeSvgError
from video_studio.providers.base import MediaResult, ProviderError
from video_studio.timeline import Provenance

type SceneSource = Mapping[str, str] | Callable[[str], str]
DOODLE_SOURCE = "doodle-kit"


class SvgKitMediaProvider:
    """Resolve the media query as a scene ID and render a still on the requested canvas."""

    name = "doodle"

    def __init__(self, source: SceneSource, *, timeout_s: float = 30, sheet: CharacterSheet | None = None) -> None:
        # Snapshot the manifest: a caller must not mutate a bound job's scene source.
        self._source = dict(source) if isinstance(source, Mapping) else source
        self._timeout_s = timeout_s
        self._sheet = sheet

    def manifest_digest(self) -> str | None:
        """Identify the exact configured scene bytes, kit and character sheet for resume."""
        if not isinstance(self._source, Mapping):
            return None  # A callable has no stable manifest to attest.
        payload = {
            "scenes": dict(self._source),
            "kit": scene_digest(_doodle_kit()[0]),
            "sheet": self._sheet.model_dump(mode="json") if self._sheet is not None else None,
        }
        return scene_digest(json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":")))

    def fetch(self, query: str, index: int, out_dir: Path, width: int, height: int) -> MediaResult:
        try:
            fragment = self._source[query] if isinstance(self._source, Mapping) else self._source(query)
        except KeyError as exc:
            raise ProviderError(f"no doodle fragment for scene {query!r}", retryable=False) from exc
        except UnsafeSvgError as exc:
            raise ProviderError(f"unsafe doodle fragment: {exc}", retryable=False) from exc
        except OSError as exc:
            raise ProviderError(f"doodle scene source failed: {exc}", retryable=True) from exc
        if not isinstance(fragment, str):
            raise ProviderError("doodle scene source must return an SVG fragment string", retryable=False)
        try:
            if self._sheet is not None:
                report = check_fragment(fragment, self._sheet)
                if not report.passed:
                    raise ProviderError(f"character lock: scene {query!r}: {report.violations[0]}", retryable=False)
            svg = compose_scene(fragment, canvas=(width, height))
            path = out_dir / "doodle" / f"{scene_digest(svg)}.png"
            path.parent.mkdir(parents=True, exist_ok=True)
            # A lock per digest also deduplicates simultaneous requests from director workers or a resumed job.
            # Lock an existing file description. Concurrent creation-mode opens can
            # each acquire an exclusive flock on a Docker Desktop bind mount.
            lock_path = path.with_suffix(".lock")
            with contextlib.suppress(FileExistsError):
                lock_path.touch(exist_ok=False)
            with lock_path.open("r+b") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                if not valid_png(path, width, height, MAX_PNG_BYTES):
                    rasterize_svg(svg, path, width=width, height=height, timeout_s=self._timeout_s)
        except (ValueError, GraphicsRenderError) as exc:
            raise ProviderError(f"doodle scene could not be rendered: {exc}", retryable=False) from exc
        except OSError as exc:
            raise ProviderError(f"doodle scene could not be rendered: {exc}", retryable=True) from exc
        return MediaResult(path=path, kind="image", provenance=Provenance(source=DOODLE_SOURCE, license="generated"))
