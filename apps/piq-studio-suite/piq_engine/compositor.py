from __future__ import annotations
"""
PIQ Compositor Gate
Enforces:
1. Strict ban on FFmpeg 'zoompan' (anti-jitter).
2. 1:1 1920x1080 Apple ProRes 4444 transparent V3 overlays.
3. No burned-in subtitles.
"""
import re
import subprocess
from pathlib import Path

class CompositorGate:
    @staticmethod
    def audit_ffmpeg_cmd(cmd_list: list[str]):
        cmd_str = " ".join(cmd_list)
        if "zoompan" in cmd_str.lower():
            raise RuntimeError(
                "❌ GATE 2 VIOLATION: Hard ban on FFmpeg 'zoompan'. "
                "Integer CPU scaling causes letter/border jitter. "
                "Use DaVinci Resolve GPU Dynamic Zoom or Lanczos scale on V1 only."
            )
        if "drawtext" in cmd_str.lower() and "subtitles" in cmd_str.lower():
            raise RuntimeError(
                "❌ GATE 2 VIOLATION: Hard ban on burned-in bottom subtitle pill. "
                "Export standalone .srt for YouTube Studio & Resolve ST1."
            )

    @classmethod
    def run_safe_ffmpeg(cls, cmd_list: list[str], check=True) -> subprocess.CompletedProcess:
        cls.audit_ffmpeg_cmd(cmd_list)
        return subprocess.run(cmd_list, check=check)

    @classmethod
    def render_prores4444_overlay(cls, input_image: Path, duration_sec: float, output_mov: Path):
        """Renders 1:1 1920x1080 transparent Apple ProRes 4444 overlay for Track V3."""
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-loop", "1", "-t", f"{duration_sec:.3f}", "-i", str(input_image),
            "-c:v", "prores_ks", "-profile:v", "4444", "-pix_fmt", "yuva444p10le",
            "-r", "30", "-s", "1920x1080",
            str(output_mov)
        ]
        cls.audit_ffmpeg_cmd(cmd)
        subprocess.run(cmd, check=True)
