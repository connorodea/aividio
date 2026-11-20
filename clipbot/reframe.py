"""Smart 9:16 speaker/face tracking crop + 2-speaker podcast split-screen detector.

Analyzes sampled video frames within `[start_ms, end_ms]` using YCbCr skin/face density clustering:
  - 1 dominant horizontal speaker cluster -> `speaker_crop` (9:16 crop centered on speaker's horizontal position)
  - 2 well-separated horizontal speaker clusters on a widescreen video -> `split_screen`
    (left speaker stacked on top 1080x960, right speaker on bottom 1080x960)
  - `quote_card` -> classic clip-machine vertical quote-post card (top header + centered video)
"""

from __future__ import annotations

import io
import statistics
import subprocess
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from .models import LayoutMode

CANVAS_W = 1080
CANVAS_H = 1920


@dataclass(frozen=True)
class FramingPlan:
    """Resolved 9:16 framing plan for a clip."""

    mode: str  # "speaker_crop" | "split_screen" | "quote_card"
    primary_center_x: float = 0.5
    secondary_center_x: float | None = None


def detect_skin_peaks(img: Image.Image) -> list[float]:
    """Return 0, 1, or 2 normalized horizontal face/skin cluster centers in `[0.0, 1.0]`."""
    small = img.convert("RGB").resize((120, max(4, round(120 * img.height / max(1, img.width)))))
    ycc = small.convert("YCbCr")
    w, h = ycc.size
    rows = max(2, int(h * 0.78))
    col_hits = [0] * w
    px = ycc.load()
    total = 0
    for y in range(rows):
        for x in range(w):
            luma, cb, cr = px[x, y]
            if luma > 55 and 77 <= cb <= 128 and 133 <= cr <= 175:
                col_hits[x] += 1
                total += 1
    if total / (w * rows) < 0.008:
        return []

    # Smooth 5-column moving window to find clean speaker lobes
    smoothed = [
        sum(col_hits[max(0, i - 2) : min(w, i + 3)]) / min(5, min(w, i + 3) - max(0, i - 2))
        for i in range(w)
    ]
    peak_threshold = max(smoothed) * 0.32
    # Check left half vs right half for 2-speaker side-by-side studio shot
    mid = w // 2
    left_sum = sum(col_hits[:mid])
    right_sum = sum(col_hits[mid:])
    if left_sum >= total * 0.22 and right_sum >= total * 0.22:
        left_c = sum((x + 0.5) * col_hits[x] for x in range(mid)) / max(1, left_sum) / w
        right_c = sum((x + 0.5) * col_hits[x] for x in range(mid, w)) / max(1, right_sum) / w
        # Ensure genuine separation (>= 0.28 frame width) and a valley between them
        valley_lo = int(left_c * w)
        valley_hi = max(valley_lo + 1, int(right_c * w))
        valley_min = min(smoothed[valley_lo:valley_hi]) if valley_hi > valley_lo else max(smoothed)
        if (right_c - left_c) >= 0.28 and valley_min <= peak_threshold * 1.6:
            return [round(left_c, 4), round(right_c, 4)]

    center = sum((x + 0.5) * n for x, n in enumerate(col_hits)) / total / w
    return [round(center, 4)]


def plan_framing(
    source_path: Path,
    start_ms: int,
    end_ms: int,
    src_width: int,
    src_height: int,
    requested: LayoutMode = "auto",
    speaker_count: int = 1,
    samples: int = 5,
) -> FramingPlan:
    """Inspect frames in `[start_ms, end_ms]` and resolve `speaker_crop`, `split_screen`, or `quote_card`."""
    if requested == "quote_card":
        return FramingPlan(mode="quote_card", primary_center_x=0.5)
    if requested == "split_screen" and src_width <= src_height:
        # Already vertical video: split-screen makes no sense; fall back cleanly to speaker crop
        requested = "speaker_crop"

    dur_ms = max(200, end_ms - start_ms)
    single_centers: list[float] = []
    dual_pairs: list[tuple[float, float]] = []

    for k in range(samples):
        ts_s = (start_ms + dur_ms * (k + 1) / (samples + 1)) / 1000.0
        proc = subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-ss",
                f"{ts_s:.3f}",
                "-i",
                str(source_path),
                "-frames:v",
                "1",
                "-vf",
                "scale=240:-2",
                "-f",
                "image2pipe",
                "-c:v",
                "png",
                "-",
            ],
            capture_output=True,
            check=False,
            timeout=20,
        )
        if proc.returncode != 0 or not proc.stdout:
            continue
        try:
            peaks = detect_skin_peaks(Image.open(io.BytesIO(proc.stdout)))
        except Exception:
            peaks = []
        if len(peaks) == 2:
            dual_pairs.append((peaks[0], peaks[1]))
        elif len(peaks) == 1:
            single_centers.append(peaks[0])

    if requested == "split_screen":
        if dual_pairs:
            lc = statistics.median(p[0] for p in dual_pairs)
            rc = statistics.median(p[1] for p in dual_pairs)
            return FramingPlan(mode="split_screen", primary_center_x=lc, secondary_center_x=rc)
        return FramingPlan(mode="split_screen", primary_center_x=0.27, secondary_center_x=0.73)

    if requested == "auto" and src_width > src_height * 1.15:
        # Auto split-screen when 2 faces appear consistently OR 2+ diarized speakers share a wide two-shot
        if len(dual_pairs) >= max(2, samples // 2):
            lc = statistics.median(p[0] for p in dual_pairs)
            rc = statistics.median(p[1] for p in dual_pairs)
            return FramingPlan(mode="split_screen", primary_center_x=lc, secondary_center_x=rc)
        if speaker_count >= 2 and len(dual_pairs) >= 1 and not single_centers:
            lc, rc = dual_pairs[0]
            return FramingPlan(mode="split_screen", primary_center_x=lc, secondary_center_x=rc)

    all_x = single_centers + [p[0] for p in dual_pairs]
    center_x = statistics.median(all_x) if all_x else 0.5
    return FramingPlan(mode="speaker_crop", primary_center_x=max(0.12, min(0.88, center_x)))


def crop_box(src_w: int, src_h: int, target_w: int, target_h: int, center_x: float) -> tuple[int, int, int, int]:
    """Largest `(w, h, x, y)` window matching `target_w:target_h` centered horizontally at `center_x`."""
    if src_w * target_h >= src_h * target_w:
        h = src_h - (src_h % 2)
        w = min(src_w, round(h * target_w / target_h))
        w -= w % 2
        x = max(0, min(src_w - w, round(center_x * src_w - w / 2)))
        return max(2, w), max(2, h), x, 0
    w = src_w - (src_w % 2)
    h = min(src_h, round(w * target_h / target_w))
    h -= h % 2
    y = max(0, min(src_h - h, round((src_h - h) * 0.38)))
    return max(2, w), max(2, h), 0, y
