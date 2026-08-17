from __future__ import annotations

import json
import shutil
from pathlib import Path

from ..config import AppConfig
from ..utils import run


def transcribe(video: Path, cfg: AppConfig, out_dir: Path) -> Path:
    """Run whisper-cli with full word-token timings. Returns word-timings JSON path.

    Uses `-ojf` (output-json-full): token-level timestamps under
    `transcription[*].tokens[*]` with `text` and `offsets.from/to` in ms.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    json_out = out_dir / "words.json"
    if json_out.exists():
        return json_out
    audio_wav = out_dir / "audio.wav"

    model = Path(cfg.pipeline.whisper_model).expanduser()
    if not model.exists():
        raise RuntimeError(f"whisper model not found: {model}")
    cli = cfg.pipeline.whisper_cli
    if shutil.which(cli) is None and not Path(cli).exists():
        raise RuntimeError(f"whisper-cli not found: {cli}")

    run([
        "ffmpeg", "-y", "-i", str(video),
        "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(audio_wav),
    ])
    run([
        cli,
        "-m", str(model),
        "-f", str(audio_wav),
        "-ojf",
        "--output-file", str(out_dir / "raw"),
    ])
    produced = out_dir / "raw.json"
    if produced.exists():
        produced.rename(json_out)
    if not json_out.exists():
        raise RuntimeError("whisper-cli produced no JSON output")
    return json_out
