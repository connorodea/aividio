"""Negative controls for the decoded-sample oracle, using real encoded media."""

from __future__ import annotations

import math
import shutil
import struct
import subprocess
import wave

import pytest
from PIL import Image, ImageDraw

from tests._creative_motion_evidence import (
    FPS,
    FRAMES,
    HEIGHT,
    RATE,
    WIDTH,
    assert_creative_motion_samples,
)


@pytest.mark.render
@pytest.mark.parametrize(
    ("defect", "message"),
    [
        (None, None),
        ("frozen", "marker x"),
        ("shifted_marker", "marker x"),
        ("swapped", "wrong 440 Hz cue"),
        ("late", "cue begins late"),
        ("early", "cue begins early"),
        ("gain", "incorrect cue gain"),
        ("mono", "decoded stereo channel count"),
        ("mute_right", "missing audible cue"),
        ("attenuate_right", "channel imbalance"),
        ("drop_first", "cue dropout"),
        ("drop_second", "cue dropout"),
        ("stray", "unexpected sound between cues"),
        ("antiphase_stray", "unexpected sound between cues"),
        ("wrong_tone_window", "wrong 440 Hz cue"),
    ],
)
def test_decoded_sample_oracle_on_real_mp4(tmp_path, defect, message):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg unavailable")
    # Independent synthetic fixtures: this validates the oracle, not the renderer.
    video = tmp_path / "frames.rgb"
    with video.open("wb") as raw:
        for frame in range(FRAMES):
            x = round(10 + 270 * (0 if defect == "frozen" else frame) / (FRAMES - 1))
            if defect == "shifted_marker":
                x += 8
            image = Image.new("RGB", (WIDTH, HEIGHT), "#101820")
            ImageDraw.Draw(image).rectangle((x, 20, x + 23, 43), fill="#FF0000")
            raw.write(image.tobytes())
    audio = tmp_path / "cues.wav"
    shift = {"late": 1 / FPS, "early": -1 / FPS}.get(defect, 0)
    frequencies = (880, 440) if defect == "swapped" else (440, 880)
    gains = (8000, 8000 if defect == "gain" else round(8000 * 10 ** (-6 / 20)))
    channels = 1 if defect == "mono" else 2
    payload = bytearray(2 * RATE * 2 * channels)
    for cue, (start, frequency, gain) in enumerate(zip((0.25, 1.25), frequencies, gains, strict=True)):
        first = round((start + shift) * RATE)
        for n in range(round(0.5 * RATE)):
            value = round(gain * math.sin(math.tau * frequency * n / RATE))
            # A 40 ms dropout/wrong tone falls outside the old edge and midpoint probes.
            if round(0.06 * RATE) <= n < round(0.10 * RATE):
                if (cue == 0 and defect == "drop_first") or (cue == 1 and defect == "drop_second"):
                    value = 0
                if cue == 0 and defect == "wrong_tone_window":
                    value = round(gain * math.sin(math.tau * 880 * n / RATE))
            right = 0 if defect == "mute_right" else round(value * 0.3) if defect == "attenuate_right" else value
            samples = (value,) if channels == 1 else (value, right)
            struct.pack_into("<" + "h" * channels, payload, 2 * channels * (first + n), *samples)
    if defect in ("stray", "antiphase_stray"):
        for n in range(round(0.04 * RATE)):
            value = round(8000 * math.sin(math.tau * 440 * n / RATE))
            right = -value if defect == "antiphase_stray" else value
            struct.pack_into("<hh", payload, 4 * (round(0.82 * RATE) + n), value, right)
    with wave.open(str(audio), "wb") as wav:
        wav.setparams((channels, 2, RATE, 0, "NONE", "not compressed"))
        wav.writeframes(payload)
    out = tmp_path / "fixture.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-nostdin",
            "-f",
            "rawvideo",
            "-pixel_format",
            "rgb24",
            "-video_size",
            f"{WIDTH}x{HEIGHT}",
            "-framerate",
            str(FPS),
            "-i",
            str(video),
            "-i",
            str(audio),
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-threads",
            "1",
            "-c:a",
            "aac",
            str(out),
        ],
        capture_output=True,
        check=True,
        timeout=30,
    )
    if message:
        with pytest.raises(AssertionError, match=message):
            assert_creative_motion_samples(ffmpeg, out)
    else:
        assert_creative_motion_samples(ffmpeg, out)
