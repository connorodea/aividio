"""
Rational Frame-Rate & Half-Open Frame Interval Engine (`studio_core/timecode.py`)

Frame convention across `studio_core`:
- All timeline and source ranges `[start_frame, end_frame)` are HALF-OPEN:
  * `start_frame` is INCLUSIVE (0-indexed).
  * `end_frame` is EXCLUSIVE (`end_frame > start_frame`).
  * `duration_frames == end_frame - start_frame`.
- When adapting to DaVinci Resolve's `AppendToTimeline` clipInfo dictionary
  (which expects inclusive `startFrame` and inclusive `endFrame`), use
  `to_resolve_inclusive_range(start_frame, end_frame)` -> `(start_frame, end_frame - 1)`.
- Cumulative beat allocation uses exact rational arithmetic (`fractions.Fraction`)
  so contiguous beats never accumulate floating-point rounding drift.
"""
from __future__ import annotations

from fractions import Fraction
from typing import List, Sequence, Tuple


class RationalFrameRate:
    def __init__(self, num: int = 30, den: int = 1):
        if num <= 0 or den <= 0:
            raise ValueError(f"Invalid rational frame rate: {num}/{den}")
        self.num = int(num)
        self.den = int(den)
        self.fps = Fraction(self.num, self.den)

    @classmethod
    def from_string(cls, rate_str: str) -> "RationalFrameRate":
        clean = str(rate_str).strip()
        if "/" in clean:
            parts = clean.split("/", 1)
            return cls(int(parts[0]), int(parts[1]))
        frac = Fraction(clean).limit_denominator(1001)
        return cls(frac.numerator, frac.denominator)

    @property
    def float_fps(self) -> float:
        return float(self.fps)

    def sec_to_frames(self, seconds: float | Fraction) -> int:
        s_frac = seconds if isinstance(seconds, Fraction) else Fraction(str(seconds))
        exact = s_frac * self.fps
        # Round half to even on exact rational boundary
        return int(round(exact))

    def frames_to_sec(self, frames: int) -> float:
        return float(Fraction(int(frames), 1) / self.fps)

    def frames_to_exact_sec(self, frames: int) -> Fraction:
        return Fraction(int(frames), 1) / self.fps

    def frames_to_fcpxml_time(self, frames: int) -> str:
        if frames == 0:
            return "0s"
        sec_frac = Fraction(int(frames) * self.den, self.num)
        return f"{sec_frac.numerator}/{sec_frac.denominator}s"

    def frames_to_tc(self, frames: int) -> str:
        nominal = int(round(self.float_fps))
        f = int(frames) % nominal
        tot_s = int(frames) // nominal
        s = tot_s % 60
        m = (tot_s // 60) % 60
        h = tot_s // 3600
        return f"{h:02d}:{m:02d}:{s:02d}:{f:02d}"

    def frames_to_srt_tc(self, frames: int) -> str:
        total_ms = int(round(float(self.frames_to_exact_sec(frames) * 1000)))
        h = total_ms // 3_600_000
        rem = total_ms % 3_600_000
        m = rem // 60_000
        rem %= 60_000
        s = rem // 1000
        ms = rem % 1000
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

    @staticmethod
    def to_resolve_inclusive_range(start_frame: int, end_frame: int) -> Tuple[int, int]:
        """Converts half-open [start_frame, end_frame) to Resolve's inclusive (startFrame, endFrame)."""
        if end_frame <= start_frame:
            raise ValueError(f"Empty or inverted half-open range [{start_frame}, {end_frame})")
        return int(start_frame), int(end_frame) - 1

    def allocate_contiguous_frames(
        self, durations_sec: Sequence[float | Fraction], origin_frame: int = 0
    ) -> List[Tuple[int, int]]:
        """
        Maps contiguous segment durations into gapless half-open `[start_frame, end_frame)` intervals
        anchored to cumulative exact time so rounding errors never accumulate across cuts.
        """
        intervals: List[Tuple[int, int]] = []
        cum_sec = Fraction(0, 1)
        prev_end = int(origin_frame)
        for dur in durations_sec:
            d_frac = dur if isinstance(dur, Fraction) else Fraction(str(dur))
            if d_frac <= 0:
                raise ValueError(f"Duration must be positive, got {dur}")
            cum_sec += d_frac
            target_end = int(origin_frame) + self.sec_to_frames(cum_sec)
            if target_end <= prev_end:
                target_end = prev_end + 1
            intervals.append((prev_end, target_end))
            prev_end = target_end
        return intervals
