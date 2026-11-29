"""Decoded-sample assertions for the fixed two-cue creative motion fixture.

Test-only oracle: do not use these fixture-specific colors or frequencies in
production artifact validation.
"""

from __future__ import annotations

import math
import subprocess
import sys
from array import array
from pathlib import Path

WIDTH, HEIGHT, FPS, FRAMES, RATE = 320, 240, 12, 24, 44100


def _decode(ffmpeg: str, path: Path, args: list[str]) -> bytes:
    return subprocess.run(
        [ffmpeg, "-v", "error", "-nostdin", "-xerror", "-threads", "1", "-i", str(path), *args, "pipe:1"],
        capture_output=True,
        check=True,
        timeout=30,
    ).stdout


def assert_marker_frames(raw: bytes) -> None:
    """Check every decoded frame, not only the output's reported frame count."""
    stride = WIDTH * HEIGHT * 3
    assert len(raw) == FRAMES * stride, "decoded RGB frame count/dimensions"
    for frame in range(FRAMES):
        # The red 24x24 marker is on the dark background above the white title.
        # Inspect the whole frame so stray red pixels also fail the fixture.
        start = frame * stride
        rgb = memoryview(raw)[start : start + stride]
        xs, ys = [], []
        for pixel, (r, g, b) in enumerate(zip(rgb[0::3], rgb[1::3], rgb[2::3], strict=True)):
            if r > 160 and g < 90 and b < 90:
                y, x = divmod(pixel, WIDTH)
                xs.append(x)
                ys.append(y)
        assert 400 <= len(xs) <= 650, f"frame {frame}: missing or malformed red marker"
        expected_x = 10 + 270 * frame / (FRAMES - 1) + 11.5
        assert abs(sum(xs) / len(xs) - expected_x) <= 2, f"frame {frame}: marker x"
        assert abs(sum(ys) / len(ys) - 31.5) <= 2, f"frame {frame}: marker y"


def _window(pcm: array, start: float, end: float) -> array:
    return pcm[round(start * RATE) : round(end * RATE)]


def _rms(samples: array) -> float:
    return math.sqrt(sum(s * s for s in samples) / len(samples))


def _tone_fraction(samples: array, frequency: int) -> float:
    """Fraction of RMS explained by one sinusoid; independent of phase."""
    omega = math.tau * frequency / RATE
    real = sum(s * math.cos(omega * n) for n, s in enumerate(samples))
    imag = sum(s * math.sin(omega * n) for n, s in enumerate(samples))
    return math.sqrt(2) * math.hypot(real, imag) / (len(samples) * _rms(samples))


def assert_two_cues(raw: bytes) -> None:
    """Verify cue identity, timing, silence and relative gain on decoded AAC."""
    pcm = array("h")
    pcm.frombytes(raw)
    if sys.byteorder != "little":
        pcm.byteswap()
    # AAC may expose at most one trailing 1024-sample block of padding.
    assert 2 * RATE <= len(pcm) <= 2 * RATE + 1024, "decoded PCM length"
    first = _window(pcm, 0.35, 0.65)
    second = _window(pcm, 1.35, 1.65)
    first_rms, second_rms = _rms(first), _rms(second)
    assert min(first_rms, second_rms) > 500, "missing audible cue"
    for samples, wanted, other in ((first, 440, 880), (second, 880, 440)):
        assert _tone_fraction(samples, wanted) > 0.85, f"wrong {wanted} Hz cue"
        assert _tone_fraction(samples, other) < 0.12, f"unexpected {other} Hz cue"
    assert 0.4 < second_rms / first_rms < 0.6, "incorrect cue gain"
    # Sample 40–60 ms either side of each edge, clear of AAC transients but
    # close enough to detect a whole-frame scheduling error at 12 fps.
    for edge, reference in ((0.25, first_rms), (1.25, second_rms)):
        assert _rms(_window(pcm, edge - 0.06, edge - 0.04)) < 100, "cue begins early"
        assert _rms(_window(pcm, edge + 0.04, edge + 0.06)) > 0.65 * reference, "cue begins late"
    for edge, reference in ((0.75, first_rms), (1.75, second_rms)):
        assert _rms(_window(pcm, edge - 0.06, edge - 0.04)) > 0.65 * reference, "cue ends early"
        assert _rms(_window(pcm, edge + 0.04, edge + 0.06)) < 100, "cue ends late"
    for start, end in ((0.05, 0.15), (0.9, 1.1), (1.85, 1.95)):
        assert _rms(_window(pcm, start, end)) < 100, "unexpected sound between cues"


def assert_creative_motion_samples(ffmpeg: str, path: Path) -> None:
    video = _decode(
        ffmpeg,
        path,
        [
            "-map",
            "0:v:0",
            "-frames:v",
            str(FRAMES + 1),
            "-fps_mode",
            "passthrough",
            "-pix_fmt",
            "rgb24",
            "-f",
            "rawvideo",
        ],
    )
    assert_marker_frames(video)
    audio = _decode(ffmpeg, path, ["-map", "0:a:0", "-ac", "1", "-ar", str(RATE), "-f", "s16le"])
    assert_two_cues(audio)
