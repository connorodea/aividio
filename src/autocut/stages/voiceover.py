from __future__ import annotations

from pathlib import Path

from openai import OpenAI

from ..config import AppConfig


def generate_voiceover(script: str, cfg: AppConfig, out_dir: Path) -> Path:
    """Generate a VO track from script text. Returns mp3 path."""
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "voiceover.mp3"
    if out.exists():
        return out
    if not script.strip():
        raise ValueError("voiceover script is empty")
    client = OpenAI()
    with client.audio.speech.with_streaming_response.create(
        model=cfg.tts.model,
        voice=cfg.tts.voice,
        input=script,
        speed=cfg.tts.rate,
    ) as response:
        response.stream_to_file(out)
    return out


def voiceover_cues(script: str, seg_times: list[tuple[float, float]], out_dir: Path) -> Path:
    """Split script roughly evenly across keep-segments -> simple timed SRT."""
    lines = [l for l in script.strip().splitlines() if l.strip()]
    if not lines:
        raise ValueError("script has no lines")
    total = seg_times[-1][1] if seg_times else 1.0
    per = total / len(lines)
    cues: list[str] = []
    for i, line in enumerate(lines):
        s = i * per
        e = min((i + 1) * per, total)
        cues.append(f"{i+1}\n{_srt(s)} --> {_srt(e)}\n{line}\n")
    out = out_dir / "voiceover.srt"
    out.write_text("\n".join(cues), encoding="utf-8")
    return out


def _srt(t: float) -> str:
    ms = int(round(t * 1000))
    h, rem = divmod(ms, 3600000)
    m, rem = divmod(rem, 60000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"
