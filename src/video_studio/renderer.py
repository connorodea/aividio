"""FFmpeg-based video renderer from timeline specification."""

import subprocess
import json
import tempfile
from pathlib import Path
from typing import Optional


def render_video(timeline: dict, output_path: str) -> bool:
    """Render MP4 from canonical timeline JSON.

    Args:
        timeline: Canonical timeline spec (see schema.Timeline)
        output_path: Output MP4 file path

    Returns:
        True on success, False on failure
    """
    resolution = timeline["resolution"]
    framerate = timeline["framerate"]
    duration_s = timeline["duration_ms"] / 1000.0

    # For MVP, render a simple composition with color background
    # TODO: Implement full scene composition with:
    # - Text rendering
    # - Video clip composition
    # - Audio mixing
    # - Caption overlay

    try:
        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel", "error",
            "-y",
            "-f", "lavfi",
            "-i", f"color=c=0x14213d:s={resolution['width']}x{resolution['height']}:r={framerate}",
            "-f", "lavfi",
            "-i", "anullsrc=r=44100:cl=stereo",
            "-t", str(duration_s),
            "-c:v", "libx264",
            "-pix_fmt", "yuv420p",
            "-preset", "fast",
            "-c:a", "aac",
            "-shortest",
            output_path,
        ]

        result = subprocess.run(cmd, capture_output=True, timeout=300)
        return result.returncode == 0

    except Exception as e:
        print(f"Render failed: {e}")
        return False


def generate_srt_captions(timeline: dict, output_path: str) -> bool:
    """Generate SRT subtitle file from timeline captions.

    Args:
        timeline: Canonical timeline spec
        output_path: Output SRT file path

    Returns:
        True on success
    """
    try:
        srt_content = []
        caption_index = 1

        for scene in timeline.get("scenes", []):
            if scene.get("type") == "caption":
                start_ms = scene["start_ms"]
                duration_ms = scene["duration_ms"]
                end_ms = start_ms + duration_ms

                start_time = format_timecode(start_ms)
                end_time = format_timecode(end_ms)
                text = scene["text"]

                srt_content.append(f"{caption_index}")
                srt_content.append(f"{start_time} --> {end_time}")
                srt_content.append(text)
                srt_content.append("")

                caption_index += 1

        with open(output_path, "w") as f:
            f.write("\n".join(srt_content))

        return True

    except Exception as e:
        print(f"Caption generation failed: {e}")
        return False


def format_timecode(ms: int) -> str:
    """Convert milliseconds to SRT timecode format (HH:MM:SS,mmm)."""
    total_seconds = ms // 1000
    milliseconds = ms % 1000

    hours = total_seconds // 3600
    minutes = (total_seconds % 3600) // 60
    seconds = total_seconds % 60

    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{milliseconds:03d}"
