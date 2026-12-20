"""Active-speaker face-tracking 16:9 -> 9:16 auto-reframe with smoothed camera pan and center-crop fallback."""

from __future__ import annotations

import importlib
import importlib.util
import json
import math
import os
import shutil
import subprocess
import tempfile
import uuid
from collections import deque
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

import numpy as np
from PIL import Image
from sqlalchemy.orm import Session

from video_studio.db import Job, Upload
from video_studio.proc import DEFAULT_MAX_STDERR_BYTES, DEFAULT_MAX_STDOUT_BYTES, OutputLimitExceeded, run_bounded
from video_studio.render import BT709, BT709_OUT

ReframeMode = Literal["face_tracked", "center_fallback"]
DetectorChoice = Literal["auto", "mediapipe", "builtin"]

_SAFE_ENV_KEYS = ("PATH", "TMPDIR", "LANG", "LC_ALL", "HOME")
_DEFAULT_SAFE_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
_FFMPEG_THREADS = ("-threads", "2")
_ANALYSIS_W = 320
_ANALYSIS_H = 180


class AutoReframeError(RuntimeError):
    """Raised when source inspection, frame extraction, or FFmpeg reframing fails."""


class ReframeDetectorUnavailableError(AutoReframeError, ImportError):
    """Raised when an optional face detector backend (such as mediapipe) is not installed."""


class ReframeResourceNotFoundError(LookupError):
    """Raised with strict HTTP 404 semantics on cross-tenant access, missing resources, or path escapes."""

    status_code: int = 404

    def __init__(self, message: str = "reframe resource not found") -> None:
        super().__init__(message)
        self.status_code = 404


@dataclass(frozen=True)
class FaceDetection:
    """Normalized face bounding box and mouth-motion speaker activity score in [0, 1] coordinates."""

    x_center_norm: float
    y_center_norm: float
    width_norm: float
    height_norm: float
    confidence: float
    speaker_activity: float = 0.0


@runtime_checkable
class FaceDetector(Protocol):
    """Pluggable frame-level face and active-speaker detector interface."""

    name: str

    def detect_frame(
        self,
        rgb_frame: np.ndarray,
        *,
        prev_rgb_frame: np.ndarray | None = None,
        timestamp_s: float = 0.0,
    ) -> list[FaceDetection]: ...


@dataclass(frozen=True)
class ReframeKeyframe:
    timestamp_s: float
    crop_x: int
    crop_y: int
    target_center_x: float
    faces_count: int


@dataclass(frozen=True)
class ReframePlan:
    mode: ReframeMode
    fallback_center_crop: bool
    fallback_reason: str | None
    detector_name: str
    source_width: int
    source_height: int
    scaled_width: int
    scaled_height: int
    output_width: int
    output_height: int
    fps: int
    duration_s: float
    sampled_frames: int
    faces_detected_frames: int
    speaker_in_frame_ratio: float
    keyframes: tuple[ReframeKeyframe, ...]


@dataclass(frozen=True)
class ReframeRenderReport:
    output_mp4: Path
    plan: ReframePlan
    source_duration_ms: int
    output_duration_ms: int
    verify_json_path: Path | None = None


def _scrubbed_env() -> dict[str, str]:
    env = {k: v for k in _SAFE_ENV_KEYS if (v := os.environ.get(k))}
    env.setdefault("PATH", _DEFAULT_SAFE_PATH)
    return env


def _binary(name: Literal["ffmpeg", "ffprobe"]) -> str:
    exe = shutil.which(name, path=_scrubbed_env().get("PATH"))
    if not exe:
        raise AutoReframeError(f"{name} is not installed")
    return exe


def _run_media_cmd(cmd: list[str], *, timeout_s: int) -> subprocess.CompletedProcess[str]:
    """Run an isolated media subprocess via `video_studio.proc.run_bounded` (no fork-time callbacks)."""
    if timeout_s <= 0:
        raise ValueError("timeout_s must be positive")
    try:
        proc = run_bounded(
            cmd,
            timeout=float(timeout_s),
            cpu_limit=True,
            max_stdout_bytes=DEFAULT_MAX_STDOUT_BYTES,
            max_stderr_bytes=DEFAULT_MAX_STDERR_BYTES,
            on_overflow="truncate",
            env=_scrubbed_env(),
            text=True,
        )
    except subprocess.TimeoutExpired as exc:
        raise AutoReframeError(f"{Path(cmd[0]).name} timed out after {timeout_s}s") from exc
    except OutputLimitExceeded as exc:
        raise AutoReframeError(f"{Path(cmd[0]).name} output exceeded safe limit: {exc}") from exc
    except OSError as exc:
        raise AutoReframeError(f"{Path(cmd[0]).name} failed to start: {exc}") from exc

    if proc.returncode != 0:
        tail = str(proc.stderr or "")[-1800:].strip()
        raise AutoReframeError(f"{Path(cmd[0]).name} failed (exit {proc.returncode}): {tail}")
    return proc


@contextmanager
def _atomic_sibling_path(dst_path: Path) -> Iterator[Path]:
    dst = Path(dst_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    suffix = dst.suffix or ".tmp"
    fd, raw_tmp = tempfile.mkstemp(prefix=f".{dst.stem}.", suffix=suffix, dir=str(dst.parent))
    os.close(fd)
    tmp = Path(raw_tmp)
    try:
        yield tmp
        os.replace(tmp, dst)
    finally:
        tmp.unlink(missing_ok=True)


def _compute_mouth_activity(
    rgb_frame: np.ndarray,
    prev_rgb_frame: np.ndarray | None,
    *,
    xmin_norm: float,
    ymin_norm: float,
    w_norm: float,
    h_norm: float,
) -> float:
    """Measure frame-to-frame lower-face/mouth pixel motion energy."""
    if prev_rgb_frame is None or prev_rgb_frame.shape != rgb_frame.shape:
        return 0.0
    h, w = rgb_frame.shape[:2]
    x0 = max(0, min(w - 1, int(round((xmin_norm + 0.15 * w_norm) * w))))
    x1 = max(x0 + 1, min(w, int(round((xmin_norm + 0.85 * w_norm) * w))))
    y0 = max(0, min(h - 1, int(round((ymin_norm + 0.42 * h_norm) * h))))
    y1 = max(y0 + 1, min(h, int(round((ymin_norm + 0.96 * h_norm) * h))))

    curr_roi = rgb_frame[y0:y1, x0:x1].astype(np.float32)
    prev_roi = prev_rgb_frame[y0:y1, x0:x1].astype(np.float32)
    if curr_roi.size == 0:
        return 0.0
    return float(np.mean(np.abs(curr_roi - prev_roi)))


class MediaPipeFaceDetector:
    """Lazy MediaPipe (Apache-2.0) face detector with mouth-ROI active-speaker scoring."""

    name: str = "mediapipe"

    def __init__(
        self,
        *,
        min_detection_confidence: float = 0.5,
        mp_module: Any | None = None,
        model_asset_path: str | Path | None = None,
    ) -> None:
        if mp_module is None:
            try:
                loaded = importlib.import_module("mediapipe")
            except ImportError as exc:
                raise ReframeDetectorUnavailableError("mediapipe is not installed") from exc
            if loaded is None:
                raise ReframeDetectorUnavailableError("mediapipe is not installed")
            mp_module = loaded

        self._mp = mp_module
        self._min_conf = min_detection_confidence
        self._solutions_detector: Any | None = None
        self._tasks_detector: Any | None = None

        solutions = getattr(mp_module, "solutions", None)
        face_det_mod = getattr(solutions, "face_detection", None) if solutions is not None else None
        tasks_mod = getattr(mp_module, "tasks", None)
        tasks_vision = getattr(tasks_mod, "vision", None) if tasks_mod is not None else None

        if face_det_mod is not None and hasattr(face_det_mod, "FaceDetection"):
            self._solutions_detector = face_det_mod.FaceDetection(
                min_detection_confidence=min_detection_confidence,
            )
        elif tasks_vision is not None and hasattr(tasks_vision, "FaceDetector"):
            fd_cls = tasks_vision.FaceDetector
            if not isinstance(fd_cls, type) and hasattr(fd_cls, "detect"):
                self._tasks_detector = fd_cls
            elif (
                model_asset_path is not None
                and hasattr(fd_cls, "create_from_options")
                and hasattr(tasks_vision, "FaceDetectorOptions")
                and hasattr(tasks_mod, "BaseOptions")
            ):
                opts = tasks_vision.FaceDetectorOptions(
                    base_options=tasks_mod.BaseOptions(model_asset_path=str(model_asset_path)),
                    min_detection_confidence=min_detection_confidence,
                )
                self._tasks_detector = fd_cls.create_from_options(opts)
            elif callable(fd_cls):
                self._tasks_detector = fd_cls(min_detection_confidence=min_detection_confidence)
            else:
                raise ReframeDetectorUnavailableError(
                    "mediapipe.tasks.vision.FaceDetector requires model_asset_path or a detector instance"
                )
        elif hasattr(mp_module, "FaceDetector"):
            fd_obj = mp_module.FaceDetector
            self._tasks_detector = (
                fd_obj
                if (not isinstance(fd_obj, type) and hasattr(fd_obj, "detect"))
                else fd_obj(min_detection_confidence=min_detection_confidence)
            )
        else:
            raise ReframeDetectorUnavailableError("mediapipe face detection API is unavailable")

    def detect_frame(
        self,
        rgb_frame: np.ndarray,
        *,
        prev_rgb_frame: np.ndarray | None = None,
        timestamp_s: float = 0.0,
    ) -> list[FaceDetection]:
        del timestamp_s
        h, w = rgb_frame.shape[:2]
        if h <= 0 or w <= 0:
            return []

        results_out: list[FaceDetection] = []
        if self._solutions_detector is not None:
            res = self._solutions_detector.process(rgb_frame)
            raw_dets = getattr(res, "detections", None) or []
            for det in raw_dets:
                bbox = det.location_data.relative_bounding_box
                xmin = float(np.clip(bbox.xmin, 0.0, 1.0))
                ymin = float(np.clip(bbox.ymin, 0.0, 1.0))
                bw = float(np.clip(bbox.width, 0.01, 1.0 - xmin))
                bh = float(np.clip(bbox.height, 0.01, 1.0 - ymin))
                scores = getattr(det, "score", None)
                conf = float(scores[0]) if scores else self._min_conf
                activity = _compute_mouth_activity(
                    rgb_frame,
                    prev_rgb_frame,
                    xmin_norm=xmin,
                    ymin_norm=ymin,
                    w_norm=bw,
                    h_norm=bh,
                )
                results_out.append(
                    FaceDetection(
                        x_center_norm=xmin + 0.5 * bw,
                        y_center_norm=ymin + 0.5 * bh,
                        width_norm=bw,
                        height_norm=bh,
                        confidence=float(np.clip(conf, 0.0, 1.0)),
                        speaker_activity=activity,
                    )
                )
        elif self._tasks_detector is not None:
            mp_input: Any = rgb_frame
            if hasattr(self._mp, "Image") and hasattr(self._mp, "ImageFormat"):
                mp_input = self._mp.Image(image_format=self._mp.ImageFormat.SRGB, data=rgb_frame)
            res = self._tasks_detector.detect(mp_input)
            for det in getattr(res, "detections", None) or []:
                bb = det.bounding_box
                xmin = float(np.clip(bb.origin_x / w, 0.0, 1.0))
                ymin = float(np.clip(bb.origin_y / h, 0.0, 1.0))
                bw = float(np.clip(bb.width / w, 0.01, 1.0 - xmin))
                bh = float(np.clip(bb.height / h, 0.01, 1.0 - ymin))
                cats = getattr(det, "categories", None) or []
                conf = float(cats[0].score) if cats else self._min_conf
                activity = _compute_mouth_activity(
                    rgb_frame,
                    prev_rgb_frame,
                    xmin_norm=xmin,
                    ymin_norm=ymin,
                    w_norm=bw,
                    h_norm=bh,
                )
                results_out.append(
                    FaceDetection(
                        x_center_norm=xmin + 0.5 * bw,
                        y_center_norm=ymin + 0.5 * bh,
                        width_norm=bw,
                        height_norm=bh,
                        confidence=float(np.clip(conf, 0.0, 1.0)),
                        speaker_activity=activity,
                    )
                )
        return results_out


class BuiltinSpeakerFaceDetector:
    """Pure numpy + PIL skin-chrominance & active-speaker mouth-motion face detector."""

    name: str = "builtin_skin_speaker"

    def __init__(self, *, min_luma_std: float = 5.5) -> None:
        self._min_luma_std = min_luma_std

    @staticmethod
    def _resize_analysis(frame: np.ndarray) -> np.ndarray:
        if frame.shape[1] == _ANALYSIS_W and frame.shape[0] == _ANALYSIS_H:
            return frame
        with Image.fromarray(frame) as im:
            resized = im.resize((_ANALYSIS_W, _ANALYSIS_H), Image.Resampling.BILINEAR)
            return np.asarray(resized, dtype=np.uint8)

    def detect_frame(
        self,
        rgb_frame: np.ndarray,
        *,
        prev_rgb_frame: np.ndarray | None = None,
        timestamp_s: float = 0.0,
    ) -> list[FaceDetection]:
        del timestamp_s
        if rgb_frame.ndim != 3 or rgb_frame.shape[2] < 3:
            return []

        small = self._resize_analysis(rgb_frame[:, :, :3])
        prev_small = (
            self._resize_analysis(prev_rgb_frame[:, :, :3])
            if prev_rgb_frame is not None and prev_rgb_frame.shape == rgb_frame.shape
            else None
        )

        rgb_f = small.astype(np.float32)
        r_ch, g_ch, b_ch = rgb_f[:, :, 0], rgb_f[:, :, 1], rgb_f[:, :, 2]
        y_ch = 0.299 * r_ch + 0.587 * g_ch + 0.114 * b_ch
        cb_ch = 128.0 - 0.168736 * r_ch - 0.331264 * g_ch + 0.5 * b_ch
        cr_ch = 128.0 + 0.5 * r_ch - 0.418688 * g_ch - 0.081312 * b_ch

        skin = (y_ch >= 50.0) & (cb_ch >= 77.0) & (cb_ch <= 127.0) & (cr_ch >= 133.0) & (cr_ch <= 173.0)
        # Exclude bottom 16% desk/lower-torso margin to keep head clusters well-separated
        skin[int(_ANALYSIS_H * 0.84) :, :] = False

        # 2x2 pool onto 160x90 grid for sub-millisecond 8-connected component labeling
        gh, gw = _ANALYSIS_H // 2, _ANALYSIS_W // 2
        grid = skin[: gh * 2, : gw * 2].reshape(gh, 2, gw, 2).any(axis=(1, 3))
        visited = np.zeros_like(grid, dtype=bool)
        ys, xs = np.nonzero(grid)

        detections: list[FaceDetection] = []
        total_cells = gh * gw

        for sy, sx in zip(ys.tolist(), xs.tolist(), strict=False):
            if visited[sy, sx]:
                continue
            q: deque[tuple[int, int]] = deque([(sy, sx)])
            visited[sy, sx] = True
            min_x = max_x = sx
            min_y = max_y = sy
            area = 0

            while q:
                cy, cx = q.popleft()
                area += 1
                if cx < min_x:
                    min_x = cx
                if cx > max_x:
                    max_x = cx
                if cy < min_y:
                    min_y = cy
                if cy > max_y:
                    max_y = cy
                for ny in range(max(0, cy - 1), min(gh, cy + 2)):
                    for nx in range(max(0, cx - 1), min(gw, cx + 2)):
                        if grid[ny, nx] and not visited[ny, nx]:
                            visited[ny, nx] = True
                            q.append((ny, nx))

            if area < 14 or area > int(0.30 * total_cells):
                continue

            bw_cells = max_x - min_x + 1
            bh_cells = max_y - min_y + 1
            w_norm = bw_cells / gw
            h_norm = bh_cells / gh
            aspect = bh_cells / max(1, bw_cells)
            fill_ratio = area / max(1, bw_cells * bh_cells)

            if not (0.03 <= w_norm <= 0.45 and 0.06 <= h_norm <= 0.68):
                continue
            if not (0.35 <= aspect <= 3.2) or fill_ratio < 0.25:
                continue

            # Require internal luminance detail (eyes/brows/mouth/border) so flat tan boxes are ignored
            px0, px1 = max(0, min_x * 2 - 2), min(_ANALYSIS_W, (max_x + 1) * 2 + 2)
            py0, py1 = max(0, min_y * 2 - 4), min(_ANALYSIS_H, (max_y + 1) * 2 + 2)
            luma_std = float(np.std(y_ch[py0:py1, px0:px1]))
            if luma_std < self._min_luma_std:
                continue

            xmin_norm = min_x / gw
            ymin_norm = min_y / gh
            activity = _compute_mouth_activity(
                small,
                prev_small,
                xmin_norm=xmin_norm,
                ymin_norm=ymin_norm,
                w_norm=w_norm,
                h_norm=h_norm,
            )
            conf = float(np.clip(0.55 + 0.35 * min(1.0, fill_ratio) + 0.10 * min(1.0, luma_std / 30.0), 0.0, 0.99))
            detections.append(
                FaceDetection(
                    x_center_norm=xmin_norm + 0.5 * w_norm,
                    y_center_norm=ymin_norm + 0.5 * h_norm,
                    width_norm=w_norm,
                    height_norm=h_norm,
                    confidence=conf,
                    speaker_activity=activity,
                )
            )

        detections.sort(key=lambda d: (d.confidence, d.speaker_activity), reverse=True)
        return detections[:6]


def default_face_detector() -> FaceDetector:
    """Return MediaPipeFaceDetector when mediapipe is installed, else BuiltinSpeakerFaceDetector."""
    try:
        return MediaPipeFaceDetector()
    except ReframeDetectorUnavailableError:
        return BuiltinSpeakerFaceDetector()


def resolve_face_detector(
    choice: DetectorChoice = "auto",
    *,
    min_detection_confidence: float = 0.5,
) -> FaceDetector:
    """Resolve a caller-requested detector backend (`auto`, `mediapipe`, or `builtin`)."""
    if choice == "auto":
        try:
            return MediaPipeFaceDetector(min_detection_confidence=min_detection_confidence)
        except ReframeDetectorUnavailableError:
            return BuiltinSpeakerFaceDetector()
    if choice == "mediapipe":
        return MediaPipeFaceDetector(min_detection_confidence=min_detection_confidence)
    if choice == "builtin":
        return BuiltinSpeakerFaceDetector()
    raise ValueError(f"unsupported detector choice: {choice!r}")


def reframe_status() -> dict[str, Any]:
    """Report availability of FFmpeg/FFprobe and face-tracking detector backends."""
    env_path = _scrubbed_env().get("PATH")
    ffmpeg_ok = bool(shutil.which("ffmpeg", path=env_path))
    ffprobe_ok = bool(shutil.which("ffprobe", path=env_path))
    mediapipe_installed = importlib.util.find_spec("mediapipe") is not None
    mediapipe_ready = False
    mediapipe_reason = "install mediapipe (Apache-2.0) to enable MediaPipe face detection"
    if mediapipe_installed:
        try:
            MediaPipeFaceDetector()
            mediapipe_ready = True
            mediapipe_reason = "available"
        except ReframeDetectorUnavailableError as exc:
            mediapipe_reason = str(exc)

    default_detector = "mediapipe" if mediapipe_ready else "builtin_skin_speaker"
    return {
        "available": ffmpeg_ok and ffprobe_ok,
        "ffmpeg": ffmpeg_ok,
        "ffprobe": ffprobe_ok,
        "default_detector": default_detector,
        "default_output_resolution": [1080, 1920],
        "default_fps": 30,
        "detectors": {
            "mediapipe": {
                "available": mediapipe_ready,
                "license": "Apache-2.0",
                "detail": mediapipe_reason,
            },
            "builtin": {
                "available": True,
                "license": "internal",
                "detail": "Pure numpy + PIL skin-chrominance and mouth-motion active-speaker detector",
            },
        },
    }


def _cover_scale_dimensions(
    source_width: int,
    source_height: int,
    output_width: int,
    output_height: int,
) -> tuple[int, int]:
    scale = max(output_width / source_width, output_height / source_height)
    scaled_w = max(output_width, int(math.ceil(source_width * scale / 2.0)) * 2)
    scaled_h = max(output_height, int(math.ceil(source_height * scale / 2.0)) * 2)
    return scaled_w, scaled_h


def _neighborhood_activity(
    frame_detections: Sequence[tuple[float, Sequence[FaceDetection]]],
    sample_idx: int,
    x_norm: float,
    *,
    radius: int = 2,
) -> float:
    lo = max(0, sample_idx - radius)
    hi = min(len(frame_detections), sample_idx + radius + 1)
    vals: list[float] = []
    for j in range(lo, hi):
        matches = [d.speaker_activity for d in frame_detections[j][1] if abs(d.x_center_norm - x_norm) <= 0.12]
        if matches:
            vals.append(max(matches))
    return float(sum(vals) / len(vals)) if vals else 0.0


def plan_reframe_trajectory(
    frame_detections: Sequence[tuple[float, Sequence[FaceDetection]]],
    *,
    source_width: int,
    source_height: int,
    duration_s: float,
    output_width: int = 1080,
    output_height: int = 1920,
    fps: int = 30,
    detector_name: str = "builtin_skin_speaker",
    min_face_ratio: float = 0.05,
    min_hold_s: float = 0.6,
    max_pan_px_per_sec: float = 3400.0,
    deadband_px: float = 24.0,
    smoothing_alpha: float = 0.55,
) -> ReframePlan:
    """Plan a smoothed active-speaker 9:16 crop trajectory or deterministic center-crop fallback."""
    if source_width <= 0 or source_height <= 0 or output_width <= 0 or output_height <= 0:
        raise ValueError("source and output dimensions must be positive")
    if duration_s <= 0 or fps <= 0:
        raise ValueError("duration_s and fps must be positive")

    scaled_w, scaled_h = _cover_scale_dimensions(source_width, source_height, output_width, output_height)
    max_crop_x = max(0, scaled_w - output_width)
    center_crop_x = max_crop_x // 2
    center_crop_y = max(0, scaled_h - output_height) // 2

    sampled_frames = len(frame_detections)
    faces_detected_frames = sum(1 for _, dets in frame_detections if dets)

    if sampled_frames == 0 or (faces_detected_frames / sampled_frames) < min_face_ratio:
        ts_list = [ts for ts, _ in frame_detections] if frame_detections else [0.0, duration_s]
        fallback_kfs = tuple(
            ReframeKeyframe(
                timestamp_s=round(float(ts), 4),
                crop_x=center_crop_x,
                crop_y=center_crop_y,
                target_center_x=scaled_w / 2.0,
                faces_count=0,
            )
            for ts in ts_list
        )
        return ReframePlan(
            mode="center_fallback",
            fallback_center_crop=True,
            fallback_reason="no_face_detected",
            detector_name=detector_name,
            source_width=source_width,
            source_height=source_height,
            scaled_width=scaled_w,
            scaled_height=scaled_h,
            output_width=output_width,
            output_height=output_height,
            fps=fps,
            duration_s=duration_s,
            sampled_frames=sampled_frames,
            faces_detected_frames=faces_detected_frames,
            speaker_in_frame_ratio=0.0,
            keyframes=fallback_kfs,
        )

    def _score_det(idx: int, d: FaceDetection) -> float:
        area_factor = 0.4 + min(0.6, d.width_norm * d.height_norm * 14.0)
        rolling_act = _neighborhood_activity(frame_detections, idx, d.x_center_norm, radius=2)
        return d.confidence * area_factor + 0.35 * rolling_act

    # Seed initial active speaker from the earliest face-bearing samples so frame 0 starts locked on speaker 1
    first_face_idx = next(i for i, (_, dets) in enumerate(frame_detections) if dets)
    seed_best = max(frame_detections[first_face_idx][1], key=lambda d: _score_det(first_face_idx, d))
    active_x_norm = seed_best.x_center_norm
    last_switch_t = frame_detections[0][0]

    chosen_centers_px: list[tuple[float, float, int, bool]] = []
    for idx, (ts, dets) in enumerate(frame_detections):
        if not dets:
            chosen_centers_px.append((ts, active_x_norm * scaled_w, 0, False))
            continue

        scored = sorted(((_score_det(idx, d), d) for d in dets), key=lambda pair: pair[0], reverse=True)
        best_score, best_det = scored[0]

        same_track = [(sc, d) for sc, d in scored if abs(d.x_center_norm - active_x_norm) <= 0.14]
        if same_track:
            cur_score, cur_det = same_track[0]
            held_long_enough = (ts - last_switch_t) >= min_hold_s
            if best_det is not cur_det and held_long_enough and best_score > cur_score * 1.18 + 0.25:
                active_x_norm = best_det.x_center_norm
                last_switch_t = ts
            else:
                active_x_norm = 0.7 * active_x_norm + 0.3 * cur_det.x_center_norm
        else:
            if (ts - last_switch_t) >= min_hold_s * 0.5 or idx == first_face_idx:
                active_x_norm = best_det.x_center_norm
                last_switch_t = ts

        chosen_centers_px.append((ts, active_x_norm * scaled_w, len(dets), True))

    # Smooth horizontal crop trajectory with deadband + exponential smoothing + max pan velocity clamp
    first_desired = float(np.clip(chosen_centers_px[0][1] - output_width / 2.0, 0.0, float(max_crop_x)))
    cam_x = first_desired
    keyframes: list[ReframeKeyframe] = []
    in_frame_count = 0

    for idx, (ts, target_cx, f_count, has_face) in enumerate(chosen_centers_px):
        desired_x = float(np.clip(target_cx - output_width / 2.0, 0.0, float(max_crop_x)))
        if idx > 0:
            dt = max(1e-3, ts - chosen_centers_px[idx - 1][0])
            delta = desired_x - cam_x
            if abs(delta) > deadband_px:
                max_step = max_pan_px_per_sec * dt
                if abs(delta) > max_step:
                    step = math.copysign(max_step, delta)
                else:
                    step = smoothing_alpha * delta
                cam_x = float(np.clip(cam_x + step, 0.0, float(max_crop_x)))

        crop_x_int = int(round(cam_x))
        crop_x_int = max(0, min(max_crop_x, crop_x_int))
        if has_face and (crop_x_int <= target_cx <= crop_x_int + output_width):
            in_frame_count += 1

        keyframes.append(
            ReframeKeyframe(
                timestamp_s=round(float(ts), 4),
                crop_x=crop_x_int,
                crop_y=center_crop_y,
                target_center_x=round(float(target_cx), 2),
                faces_count=f_count,
            )
        )

    in_frame_ratio = in_frame_count / max(1, faces_detected_frames)
    return ReframePlan(
        mode="face_tracked",
        fallback_center_crop=False,
        fallback_reason=None,
        detector_name=detector_name,
        source_width=source_width,
        source_height=source_height,
        scaled_width=scaled_w,
        scaled_height=scaled_h,
        output_width=output_width,
        output_height=output_height,
        fps=fps,
        duration_s=duration_s,
        sampled_frames=sampled_frames,
        faces_detected_frames=faces_detected_frames,
        speaker_in_frame_ratio=round(in_frame_ratio, 4),
        keyframes=tuple(keyframes),
    )


def plan_to_dict(plan: ReframePlan, *, include_keyframes: bool = False) -> dict[str, Any]:
    """Serialize a `ReframePlan` into the canonical telemetry structure recorded in `verify.json` and job results."""
    crop_xs = [kf.crop_x for kf in plan.keyframes] or [0]
    data: dict[str, Any] = {
        "mode": plan.mode,
        "fallback_center_crop": plan.fallback_center_crop,
        "fallback_reason": plan.fallback_reason,
        "detector": plan.detector_name,
        "sampled_frames": plan.sampled_frames,
        "faces_detected_frames": plan.faces_detected_frames,
        "speaker_in_frame_ratio": plan.speaker_in_frame_ratio,
        "source_resolution": [plan.source_width, plan.source_height],
        "output_resolution": [plan.output_width, plan.output_height],
        "keyframe_count": len(plan.keyframes),
        "crop_x_min": min(crop_xs),
        "crop_x_max": max(crop_xs),
    }
    if include_keyframes:
        data["keyframes"] = [
            {
                "timestamp_s": kf.timestamp_s,
                "crop_x": kf.crop_x,
                "crop_y": kf.crop_y,
                "target_center_x": kf.target_center_x,
                "faces_count": kf.faces_count,
            }
            for kf in plan.keyframes
        ]
    return data


def _coalesce_breakpoints(keyframes: Sequence[ReframeKeyframe], *, max_points: int = 36) -> list[tuple[float, int]]:
    if not keyframes:
        return [(0.0, 0)]
    pts = [(kf.timestamp_s, kf.crop_x) for kf in keyframes]
    reduced: list[tuple[float, int]] = [pts[0]]
    for i in range(1, len(pts) - 1):
        prev_t, prev_x = reduced[-1]
        cur_t, cur_x = pts[i]
        nxt_t, nxt_x = pts[i + 1]
        if nxt_t > prev_t:
            interp = prev_x + (nxt_x - prev_x) * ((cur_t - prev_t) / (nxt_t - prev_t))
            if abs(cur_x - interp) <= 2.0:
                continue
        reduced.append((cur_t, cur_x))
    if len(pts) > 1:
        reduced.append(pts[-1])

    if len(reduced) > max_points:
        indices = np.linspace(0, len(reduced) - 1, max_points, dtype=int)
        reduced = [reduced[int(i)] for i in indices]
    return reduced


def _build_piecewise_ffmpeg_expr(points: Sequence[tuple[float, int]]) -> str:
    """Build a balanced binary-tree piecewise-linear FFmpeg expression in `t`."""
    if len(points) == 1:
        return str(points[0][1])

    segments: list[tuple[float, float, int, int]] = []
    for (t0, x0), (t1, x1) in zip(points, points[1:], strict=False):
        segments.append((t0, max(t0 + 1e-4, t1), x0, x1))

    def _seg_expr(seg: tuple[float, float, int, int]) -> str:
        t0, t1, x0, x1 = seg
        if x0 == x1:
            return str(x0)
        slope = (x1 - x0) / (t1 - t0)
        return f"({x0}+{slope:.3f}*(t-{t0:.4f}))"

    def _tree(lo: int, hi: int) -> str:
        if lo == hi:
            return _seg_expr(segments[lo])
        mid = (lo + hi) // 2
        split_t = segments[mid][1]
        return f"if(lt(t,{split_t:.4f}),{_tree(lo, mid)},{_tree(mid + 1, hi)})"

    first_t, first_x = points[0]
    last_t, last_x = points[-1]
    core = _tree(0, len(segments) - 1)
    return f"if(lte(t,{first_t:.4f}),{first_x},if(gte(t,{last_t:.4f}),{last_x},{core}))"


def update_reframe_verify_json(verify_path: Path, plan: ReframePlan) -> Path:
    """Atomically write or merge the `reframe` telemetry block into verify.json."""
    dst = Path(verify_path)
    existing: dict[str, Any] = {}
    if dst.is_file():
        try:
            loaded = json.loads(dst.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except ValueError:
            existing = {}

    existing["reframe"] = plan_to_dict(plan)

    with _atomic_sibling_path(dst) as tmp_json:
        tmp_json.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
    return dst


def _probe_source_media(media_path: Path, *, timeout_s: int = 60) -> tuple[int, int, float, bool]:
    target = Path(media_path)
    if not target.is_file():
        raise AutoReframeError(f"source video not found: {target}")

    proc = _run_media_cmd(
        [
            _binary("ffprobe"),
            "-hide_banner",
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            "-show_entries",
            "stream=codec_type,width,height,duration:format=duration",
            "-of",
            "json",
            str(target),
        ],
        timeout_s=timeout_s,
    )
    try:
        info = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AutoReframeError("ffprobe returned invalid JSON") from exc

    streams = info.get("streams") or []
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if v_stream is None:
        raise AutoReframeError(f"no video stream in {target.name}")
    has_audio = any(s.get("codec_type") == "audio" for s in streams)

    width = int(v_stream.get("width") or 0)
    height = int(v_stream.get("height") or 0)
    dur_s = float(info.get("format", {}).get("duration") or v_stream.get("duration") or 0.0)
    if width <= 0 or height <= 0 or dur_s <= 0:
        raise AutoReframeError(f"invalid video dimensions or duration in {target.name}")
    return width, height, dur_s, has_audio


def _sample_video_detections(
    src_mp4: Path,
    detector: FaceDetector,
    *,
    sample_fps: float = 12.0,
    timeout_s: int = 180,
) -> list[tuple[float, list[FaceDetection]]]:
    if sample_fps <= 0:
        raise ValueError("sample_fps must be positive")
    frame_bytes = _ANALYSIS_W * _ANALYSIS_H * 3

    with tempfile.TemporaryDirectory(prefix="reframe-frames-") as scratch:
        raw_path = Path(scratch) / "frames.rgb"
        _run_media_cmd(
            [
                _binary("ffmpeg"),
                "-nostdin",
                "-hide_banner",
                "-v",
                "error",
                "-y",
                "-protocol_whitelist",
                "file",
                "-i",
                str(src_mp4),
                "-vf",
                f"fps={sample_fps:.4f},scale={_ANALYSIS_W}:{_ANALYSIS_H}",
                *_FFMPEG_THREADS,
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                str(raw_path),
            ],
            timeout_s=timeout_s,
        )

        detections_out: list[tuple[float, list[FaceDetection]]] = []
        prev_arr: np.ndarray | None = None
        idx = 0
        with raw_path.open("rb") as fh:
            while True:
                chunk = fh.read(frame_bytes)
                if len(chunk) < frame_bytes:
                    break
                curr_arr = np.frombuffer(chunk, dtype=np.uint8).reshape((_ANALYSIS_H, _ANALYSIS_W, 3)).copy()
                ts = idx / sample_fps
                dets = detector.detect_frame(curr_arr, prev_rgb_frame=prev_arr, timestamp_s=ts)
                detections_out.append((ts, dets))
                prev_arr = curr_arr
                idx += 1
        return detections_out


def reframe_landscape_to_vertical(
    src_mp4: Path,
    out_mp4: Path,
    *,
    output_width: int = 1080,
    output_height: int = 1920,
    fps: int = 30,
    sample_fps: float = 12.0,
    detector: FaceDetector | None = None,
    verify_json_path: Path | None = None,
    timeout_s: int = 240,
    min_face_ratio: float = 0.05,
    min_hold_s: float = 0.6,
    max_pan_px_per_sec: float = 3400.0,
    deadband_px: float = 24.0,
    smoothing_alpha: float = 0.55,
) -> ReframeRenderReport:
    """Reframe a landscape source MP4 to 9:16 vertical MP4 keeping the active speaker in frame."""
    src = Path(src_mp4)
    dst = Path(out_mp4)
    src_w, src_h, src_dur_s, has_audio = _probe_source_media(src, timeout_s=min(timeout_s, 60))
    src_dur_ms = round(src_dur_s * 1000.0)

    eff_detector = detector if detector is not None else default_face_detector()
    sampled = _sample_video_detections(src, eff_detector, sample_fps=sample_fps, timeout_s=timeout_s)
    plan = plan_reframe_trajectory(
        sampled,
        source_width=src_w,
        source_height=src_h,
        duration_s=src_dur_s,
        output_width=output_width,
        output_height=output_height,
        fps=fps,
        detector_name=eff_detector.name,
        min_face_ratio=min_face_ratio,
        min_hold_s=min_hold_s,
        max_pan_px_per_sec=max_pan_px_per_sec,
        deadband_px=deadband_px,
        smoothing_alpha=smoothing_alpha,
    )

    breakpoints = _coalesce_breakpoints(plan.keyframes)
    crop_x_expr = _build_piecewise_ffmpeg_expr(breakpoints)
    crop_y = plan.keyframes[0].crop_y if plan.keyframes else 0

    vf = (
        f"scale={plan.scaled_width}:{plan.scaled_height}:flags=bicubic,"
        f"crop=w={output_width}:h={output_height}:x='{crop_x_expr}':y={crop_y},"
        f"fps={fps},setsar=1,format=yuv420p,{BT709}"
    )

    with _atomic_sibling_path(dst) as tmp_mp4:
        if has_audio:
            audio_inputs: list[str] = []
            maps = ["-map", "0:v:0", "-map", "0:a:0"]
        else:
            audio_inputs = ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
            maps = ["-map", "0:v:0", "-map", "1:a:0"]

        _run_media_cmd(
            [
                _binary("ffmpeg"),
                "-nostdin",
                "-hide_banner",
                "-y",
                "-protocol_whitelist",
                "file",
                "-i",
                str(src),
                *audio_inputs,
                "-vf",
                vf,
                *maps,
                "-t",
                f"{src_dur_s:.6f}",
                *BT709_OUT,
                *_FFMPEG_THREADS,
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "20",
                "-pix_fmt",
                "yuv420p",
                "-r",
                str(fps),
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-ar",
                "48000",
                "-movflags",
                "+faststart",
                str(tmp_mp4),
            ],
            timeout_s=timeout_s,
        )

    out_w, out_h, out_dur_s, out_has_audio = _probe_source_media(dst, timeout_s=min(timeout_s, 60))
    out_dur_ms = round(out_dur_s * 1000.0)
    if (out_w, out_h) != (output_width, output_height):
        raise AutoReframeError(f"reframed dimensions {out_w}x{out_h} != {output_width}x{output_height}")
    if not out_has_audio:
        raise AutoReframeError("reframed MP4 is missing audio stream")
    if abs(out_dur_ms - src_dur_ms) > 150:
        raise AutoReframeError(f"reframed duration {out_dur_ms}ms drifted from source {src_dur_ms}ms")

    written_verify: Path | None = None
    if verify_json_path is not None:
        written_verify = update_reframe_verify_json(verify_json_path, plan)

    return ReframeRenderReport(
        output_mp4=dst,
        plan=plan,
        source_duration_ms=src_dur_ms,
        output_duration_ms=out_dur_ms,
        verify_json_path=written_verify,
    )


def resolve_tenant_reframe_job(
    storage_root: Path,
    tenant_id: uuid.UUID,
    job_id: uuid.UUID,
    relative_path: str | Path = "reframed.mp4",
    *,
    session: Session,
    upload_id: uuid.UUID | None = None,
) -> tuple[Job, Path]:
    """Validate tenant ownership of Job/Upload and confine output path with strict 404 semantics."""
    if not isinstance(tenant_id, uuid.UUID) or not isinstance(job_id, uuid.UUID):
        raise ReframeResourceNotFoundError("job not found")

    job = session.get(Job, job_id)
    if job is None or job.tenant_id != tenant_id:
        raise ReframeResourceNotFoundError("job not found")

    if upload_id is not None:
        if not isinstance(upload_id, uuid.UUID):
            raise ReframeResourceNotFoundError("upload not found")
        upload = session.get(Upload, upload_id)
        if upload is None or upload.tenant_id != tenant_id or upload.deleted_at is not None:
            raise ReframeResourceNotFoundError("upload not found")

    rel_str = os.fspath(relative_path)
    if not isinstance(rel_str, str) or "\x00" in rel_str or not rel_str.strip():
        raise ReframeResourceNotFoundError("path not found")
    rel = Path(rel_str)
    if rel.is_absolute():
        raise ReframeResourceNotFoundError("path not found")

    base_root = Path(storage_root).resolve()
    raw_tenant_dir = base_root / str(tenant_id)
    if raw_tenant_dir.is_symlink():
        raise ReframeResourceNotFoundError("path not found")
    tenant_root = raw_tenant_dir.resolve()
    if tenant_root == base_root or not tenant_root.is_relative_to(base_root):
        raise ReframeResourceNotFoundError("path not found")

    candidate = tenant_root / rel
    if candidate.is_symlink():
        raise ReframeResourceNotFoundError("path not found")

    try:
        resolved = candidate.resolve()
    except OSError as exc:
        raise ReframeResourceNotFoundError("path not found") from exc

    if resolved == tenant_root or not resolved.is_relative_to(tenant_root):
        raise ReframeResourceNotFoundError("path not found")
    return job, resolved
