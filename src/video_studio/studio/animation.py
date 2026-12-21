"""Topic -> animated long-form video, behind a Protocol so the generator can be swapped or merged later.

The generator is the private repo connorodea/AnimationUnlimited (package `animationunlimited`, CLI `au`).
It is only ever run as a SUBPROCESS; nothing in video-studio imports its internals.

AU interface (origin/main 43480f1, read from source, not executed here):
- Command: `au make TOPIC --format F --backend {opentoonz,preview,remote} --tts {auto,openai,say} --out DIR
  [--minutes M] [--max-images N] [--no-finish]`. Formats are spec templates: short_reflection,
  short_reflection_vertical, long_listicle. There is no seed option (request.seed is recorded, not applied).
- Progress is printed on stdout as `[1/4] director`, `[2/4] voiceover`, `[3/4] animating`, `[4/4] done`.
- Outputs in DIR/<slug(topic)>/: `<slug(title)>.mp4`, `youtube.json` (written last; names the video and the
  thumbnail), `storyboard.json`, `production.json` (spec; provenance.image_generation counts images per
  provider), `captions.srt` (burned in as well; only when the format enables captions), `thumbnail.png`.
- Keys: the director needs OPENAI_API_KEY or OPENROUTER_API_KEY; images need REPLICATE_API_TOKEN, FAL_KEY or
  RUNWARE_API_KEY (default FLUX) or the OpenAI image model; the voice needs OPENAI_API_KEY (TTS) or macOS `say`.
- `preview` renders with Pillow + ffmpeg and needs no OpenToonz. It is NOT free: `au make` always calls the
  director LLM and an image provider, so a full run with no paid API is impossible. Only `au spec render
  --no-generate` on a spec whose images already exist avoids paid calls, and that path is not used here.
- The renderer is fixed at 1920x1080 @ 24 fps. 9:16 (the `_vertical` template) is declared but not rendered
  vertically, so this backend rejects it rather than hand back a landscape file.
- AU's pyproject lists explicit setuptools packages without `animationunlimited.spec`, so a plain pip install
  likely misses that package (imported by `au make`). Unverified; fix it in AU before relying on the extra.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from queue import Empty, Queue
from typing import Any, Protocol

FORMATS = ("short_reflection", "short_reflection_vertical", "long_listicle")
ASPECTS = ("16:9", "9:16")
BACKENDS = ("preview", "opentoonz", "remote")
MAX_TOPIC_CHARS = 500
_AU_ASPECTS = ("16:9",)

_SECRET_KEYS = ("OPENAI_API_KEY", "OPENROUTER_API_KEY", "REPLICATE_API_TOKEN", "FAL_KEY", "RUNWARE_API_KEY")
_PLAIN_KEYS = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "AU_PROVIDER",
    "AU_IMAGE_PROVIDER",
    "AU_IMAGE_MODEL",
    "AU_IMAGE_QUALITY",
    "AU_IMAGE_REFERENCE",
    "AU_DIRECTOR_MODEL",
    "AU_DIRECTOR_REASONING",
    "AU_TTS_MODEL",
    "AU_SAY_VOICE",
    "AU_LAYERS",
    "OPENTOONZ_APP",
    "OPENTOONZ_BIN",
    "OPENTOONZ_TCOMPOSER",
    "OPENTOONZ_STUFF",
)
ENV_ALLOWLIST = _PLAIN_KEYS + _SECRET_KEYS
_IMAGE_KEYS = ("REPLICATE_API_TOKEN", "FAL_KEY", "RUNWARE_API_KEY")
_PROGRESS = {
    1: (0.05, "writing the storyboard and images"),
    2: (0.4, "recording the voiceover"),
    3: (0.55, "animating"),
    4: (0.95, "finishing"),
}
_STEP_RE = re.compile(r"^\[(\d)/4\]")
_RETRYABLE_RE = re.compile(r"429|rate.?limit|timed? ?out|timeout|503|502|connection|temporar", re.I)

ProgressFn = Callable[[float, str], None]


class AnimationError(RuntimeError):
    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


class AnimationCancelled(AnimationError):
    def __init__(self) -> None:
        super().__init__("animation cancelled", retryable=False)


@dataclass(frozen=True)
class AnimationRequest:
    topic: str
    format: str = "short_reflection"
    aspect: str = "16:9"
    backend: str = "preview"
    seed: int | None = None

    def __post_init__(self) -> None:
        if not self.topic.strip():
            raise AnimationError("topic is empty")
        if len(self.topic) > MAX_TOPIC_CHARS:
            raise AnimationError(f"topic is longer than {MAX_TOPIC_CHARS} characters")
        if self.format not in FORMATS:
            raise AnimationError(f"unknown format {self.format!r}; choose one of {', '.join(FORMATS)}")
        if self.aspect not in ASPECTS:
            raise AnimationError(f"unknown aspect {self.aspect!r}; choose one of {', '.join(ASPECTS)}")
        if self.backend not in BACKENDS:
            raise AnimationError(f"unknown render backend {self.backend!r}; choose one of {', '.join(BACKENDS)}")


@dataclass(frozen=True)
class AnimationResult:
    video: Path
    spec_path: Path | None
    captions_path: Path | None
    duration_ms: int
    images_generated: int
    provenance: dict[str, Any] = field(default_factory=dict)


class AnimationBackend(Protocol):
    name: str

    def available(self) -> tuple[bool, str]: ...

    def generate(
        self,
        request: AnimationRequest,
        out_dir: Path,
        *,
        on_progress: ProgressFn,
        is_cancelled: Callable[[], bool],
        timeout_s: int,
    ) -> AnimationResult: ...


class _Monotonic:
    def __init__(self, fn: ProgressFn) -> None:
        self._fn = fn
        self._last = -1.0

    def __call__(self, frac: float, msg: str) -> None:
        frac = min(1.0, max(0.0, frac))
        if frac > self._last:
            self._last = frac
            self._fn(frac, msg)


def probe_video(path: Path) -> dict[str, Any]:
    """ffprobe facts for a produced mp4; raises AnimationError when it is not a playable video with audio."""
    ffprobe = shutil.which("ffprobe")
    if ffprobe is None:
        raise AnimationError("ffprobe is not installed")
    try:
        done = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "stream=codec_type,codec_name,width,height:format=duration",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise AnimationError("ffprobe timed out on the produced video") from exc
    if done.returncode != 0:
        raise AnimationError(f"the produced video is not readable: {path.name}")
    try:
        data = json.loads(done.stdout or "{}")
        duration_ms = round(float(data["format"]["duration"]) * 1000)
    except (ValueError, KeyError, TypeError) as exc:
        raise AnimationError(f"the produced video has no duration: {path.name}") from exc
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if video is None or duration_ms <= 0:
        raise AnimationError(f"the produced video has no picture: {path.name}")
    if not any(s.get("codec_type") == "audio" for s in streams):
        raise AnimationError(f"the produced video has no audio: {path.name}")
    return {
        "duration_ms": duration_ms,
        "codec": video.get("codec_name"),
        "width": video.get("width"),
        "height": video.get("height"),
    }


def _load_animationunlimited() -> list[str] | None:
    """The command that runs AU, or None when it is not installed. The only line a monorepo merge changes."""
    beside = Path(sys.executable).parent / "au"
    if beside.is_file() and os.access(beside, os.X_OK):
        return [str(beside)]
    if importlib.util.find_spec("animationunlimited") is not None:
        return [sys.executable, "-m", "animationunlimited.cli"]
    return None


def _kill_group(proc: subprocess.Popen[str]) -> None:
    for sig, wait in ((signal.SIGTERM, 5), (signal.SIGKILL, 5)):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, sig)
        try:
            proc.wait(timeout=wait)
            return
        except subprocess.TimeoutExpired:
            continue


class AnimationUnlimitedBackend:
    name = "animationunlimited"

    def __init__(self, command: list[str] | None = None, env: Mapping[str, str] | None = None) -> None:
        self._command = command
        self._source_env = env

    def _env_source(self) -> Mapping[str, str]:
        return os.environ if self._source_env is None else self._source_env

    def _resolve_command(self) -> list[str] | None:
        return self._command if self._command is not None else _load_animationunlimited()

    def _child_env(self) -> dict[str, str]:
        src = self._env_source()
        return {k: src[k] for k in ENV_ALLOWLIST if k in src}

    def _problems(self, backend: str) -> list[str]:
        src = self._env_source()
        missing: list[str] = []
        if self._resolve_command() is None:
            missing.append("animationunlimited is not installed (no `au` beside the interpreter, no module)")
        for tool in ("ffmpeg", "ffprobe"):
            if shutil.which(tool) is None:
                missing.append(f"{tool} is not on PATH")
        if not (src.get("OPENAI_API_KEY") or src.get("OPENROUTER_API_KEY")):
            missing.append("director key: set OPENAI_API_KEY or OPENROUTER_API_KEY")
        if not any(src.get(k) for k in _IMAGE_KEYS) and not (
            src.get("AU_IMAGE_PROVIDER", "").lower() == "openai" and src.get("OPENAI_API_KEY")
        ):
            missing.append("image key: set REPLICATE_API_TOKEN, FAL_KEY or RUNWARE_API_KEY")
        if not src.get("OPENAI_API_KEY") and not (sys.platform == "darwin" and shutil.which("say")):
            missing.append("voice: set OPENAI_API_KEY (macOS `say` is the only other voice)")
        if backend == "opentoonz":
            app = Path(src.get("OPENTOONZ_BIN") or Path(src.get("OPENTOONZ_APP", "/Applications/OpenToonz.app")))
            if not app.exists():
                missing.append("OpenToonz is not installed (use the preview backend)")
        if backend == "remote":
            missing.append("the remote render backend needs AU_REMOTE_* host settings, which are not supported here")
        return missing

    def available(self) -> tuple[bool, str]:
        missing = self._problems("preview")
        return (False, "; ".join(missing)) if missing else (True, "ok")

    def _tts(self) -> str:
        return "openai" if self._env_source().get("OPENAI_API_KEY") else "say"

    def _redact(self, text: str) -> str:
        src = self._env_source()
        for key in _SECRET_KEYS:
            value = src.get(key)
            if value and len(value) >= 8:
                text = text.replace(value, "[redacted]")
        return text

    def generate(
        self,
        request: AnimationRequest,
        out_dir: Path,
        *,
        on_progress: ProgressFn,
        is_cancelled: Callable[[], bool],
        timeout_s: int,
    ) -> AnimationResult:
        progress = _Monotonic(on_progress)
        if request.aspect not in _AU_ASPECTS or request.format.endswith("_vertical"):
            raise AnimationError("animationunlimited renders 16:9 only; 9:16 is not supported")
        if missing := self._problems(request.backend):
            raise AnimationError("cannot run animationunlimited: " + "; ".join(missing))
        base = self._resolve_command()
        assert base is not None  # noqa: S101 - _problems() reported it missing otherwise
        out_dir = out_dir.resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            *base,
            "make",
            "--format",
            request.format,
            "--backend",
            request.backend,
            "--tts",
            self._tts(),
            "--out",
            str(out_dir),
            "--",
            request.topic,
        ]
        err_path = out_dir / "au.stderr.log"
        progress(0.0, "starting animationunlimited")
        with err_path.open("w") as err:
            proc = subprocess.Popen(  # noqa: S603
                cmd,
                cwd=out_dir,
                env=self._child_env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=err,
                text=True,
                start_new_session=True,
            )
            lines: Queue[str] = Queue()

            def pump() -> None:
                assert proc.stdout is not None  # noqa: S101
                for line in proc.stdout:
                    lines.put(line.rstrip("\n"))

            reader = threading.Thread(target=pump, daemon=True)
            reader.start()
            deadline = time.monotonic() + timeout_s
            try:
                while proc.poll() is None:
                    self._drain(lines, progress)
                    if is_cancelled():
                        _kill_group(proc)
                        raise AnimationCancelled
                    if time.monotonic() > deadline:
                        _kill_group(proc)
                        raise AnimationError(f"animationunlimited timed out after {timeout_s}s", retryable=True)
                    time.sleep(0.05)
            except BaseException:
                if proc.poll() is None:
                    _kill_group(proc)
                raise
            finally:
                reader.join(timeout=5)
        self._drain(lines, progress)
        if proc.returncode != 0:
            tail = self._redact("\n".join(err_path.read_text(errors="replace").strip().splitlines()[-5:]))
            raise AnimationError(
                f"animationunlimited exited with code {proc.returncode}: {tail}",
                retryable=bool(_RETRYABLE_RE.search(tail)),
            )
        result = self._collect(request, out_dir)
        progress(1.0, "done")
        return result

    @staticmethod
    def _drain(lines: Queue[str], progress: _Monotonic) -> None:
        while True:
            try:
                line = lines.get_nowait()
            except Empty:
                return
            if (m := _STEP_RE.match(line)) and int(m.group(1)) in _PROGRESS:
                frac, msg = _PROGRESS[int(m.group(1))]
                progress(frac, msg)

    def _collect(self, request: AnimationRequest, out_dir: Path) -> AnimationResult:
        metas = sorted(out_dir.glob("*/youtube.json"))
        if not metas:
            raise AnimationError("animationunlimited finished but wrote no youtube.json")
        work = metas[-1].parent
        try:
            video_ref = Path(str(json.loads(metas[-1].read_text()).get("video", "")))
        except (ValueError, OSError) as exc:
            raise AnimationError("animationunlimited wrote an unreadable youtube.json") from exc
        video = next(
            (c for c in (video_ref, work / video_ref.name, out_dir / video_ref) if video_ref.name and c.is_file()),
            None,
        )
        if video is None:
            raise AnimationError("animationunlimited finished but the video file is missing")
        facts = probe_video(video)
        spec = work / "production.json"
        captions = work / "captions.srt"
        images, models = 0, []
        if spec.is_file():
            with contextlib.suppress(ValueError, OSError, AttributeError):
                prov = json.loads(spec.read_text()).get("provenance", {})
                images = sum(int(v) for v in (prov.get("image_generation") or {}).values())
                models = prov.get("models") or []
        provenance = {
            "generator": "animationunlimited",
            "format": request.format,
            "render_backend": request.backend,
            "aspect": request.aspect,
            "requested_seed": request.seed,
            "seed_applied": False,
            "models": models,
            "video": facts,
        }
        return AnimationResult(
            video=video,
            spec_path=spec if spec.is_file() else None,
            captions_path=captions if captions.is_file() else None,
            duration_ms=facts["duration_ms"],
            images_generated=images,
            provenance=provenance,
        )


class FakeBackend:
    """Deterministic stand-in: a real h264 + aac mp4 from ffmpeg lavfi sources, 3-8 s by topic length."""

    name = "fake"

    def available(self) -> tuple[bool, str]:
        if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
            return False, "ffmpeg and ffprobe are required"
        return True, "ok"

    @staticmethod
    def duration_s(topic: str) -> int:
        return 3 + len(topic.strip()) % 6

    def generate(
        self,
        request: AnimationRequest,
        out_dir: Path,
        *,
        on_progress: ProgressFn,
        is_cancelled: Callable[[], bool],
        timeout_s: int,
    ) -> AnimationResult:
        progress = _Monotonic(on_progress)
        ok, why = self.available()
        if not ok:
            raise AnimationError(why)
        out_dir.mkdir(parents=True, exist_ok=True)
        seconds = self.duration_s(request.topic)
        size = "320x180" if request.aspect == "16:9" else "180x320"
        video = out_dir / "fake_animation.mp4"
        progress(0.0, "starting")
        if is_cancelled():
            raise AnimationCancelled
        cmd = [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=c=0x335577:s={size}:r=12:d={seconds}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate=44100:duration={seconds}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(video),
        ]
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)  # noqa: S603
        progress(0.2, "rendering")
        deadline = time.monotonic() + timeout_s
        try:
            while proc.poll() is None:
                if is_cancelled():
                    proc.kill()
                    proc.wait()
                    raise AnimationCancelled
                if time.monotonic() > deadline:
                    proc.kill()
                    proc.wait()
                    raise AnimationError(f"fake animation timed out after {timeout_s}s", retryable=True)
                time.sleep(0.02)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        if proc.returncode != 0:
            raise AnimationError("fake animation: ffmpeg failed")
        progress(0.8, "writing sidecar files")
        captions = out_dir / "captions.srt"
        captions.write_text(f"1\n00:00:00,000 --> 00:00:0{min(seconds, 9)},000\n{request.topic.strip()[:80]}\n")
        spec = out_dir / "production.json"
        spec.write_text(
            json.dumps({"topic": request.topic, "format": request.format, "provenance": {"source": "fake"}})
        )
        facts = probe_video(video)
        progress(1.0, "done")
        return AnimationResult(
            video=video,
            spec_path=spec,
            captions_path=captions,
            duration_ms=facts["duration_ms"],
            images_generated=0,
            provenance={"generator": "fake", "format": request.format, "aspect": request.aspect, "video": facts},
        )


def get_backend(name: str) -> AnimationBackend:
    if name == "animationunlimited":
        return AnimationUnlimitedBackend()
    if name == "fake":
        return FakeBackend()
    raise AnimationError(f"unknown animation backend {name!r}; use 'animationunlimited' or 'fake'")
