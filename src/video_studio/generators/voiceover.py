"""Voiceover generation via Piper TTS."""

import subprocess
import os
from pathlib import Path
import uuid


def generate_voiceover(text: str, output_dir: str = "/tmp") -> str:
    """Generate voiceover audio from text using Piper TTS.

    Returns: path to generated WAV file
    """
    output_path = Path(output_dir) / f"voiceover_{uuid.uuid4()}.wav"

    cmd = [
        "espeak-ng",
        "-w", str(output_path),
        text
    ]

    subprocess.run(cmd, check=True, capture_output=True)

    return str(output_path)
