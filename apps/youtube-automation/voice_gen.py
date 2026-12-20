#!/usr/bin/env python3
"""
voice_gen — render a script JSON to an mp3 voiceover.

Providers:
  • kokoro     — local TTS via the `kokoro-onnx` Python lib (free, CPU/MPS).
                 Install on first use: `pip install kokoro-onnx soundfile`
                 plus the model bundle (downloads on first run).
  • elevenlabs — REST API. Needs ELEVENLABS_API_KEY in .env.
  • piper      — local TTS via the `piper` CLI (free). Useful fallback if
                 kokoro install is heavy.

The provider is chosen from the channel config (narration.voice_provider).

Input:  scripts/<slug>/<base>.json
Output: voiceovers/<slug>/<base>.mp3  + <base>.timing.json (per-chapter start times)

Usage:
    ./voice_gen.py scripts/jung-wisdom/20260601_jung-wisdom_the-shadow.json \\
        --config channels/jung-wisdom/config.yml
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml
from env_utils import load_dotenv_safe

FFMPEG = shutil.which("ffmpeg") or "ffmpeg"


# ---------------------------------------------------------------------------
# Provider: ElevenLabs (HTTP)
# ---------------------------------------------------------------------------


def tts_elevenlabs(text: str, voice_id: str, out_wav: Path) -> None:
    api_key = os.environ.get("ELEVENLABS_API_KEY")
    if not api_key:
        raise SystemExit("ELEVENLABS_API_KEY not set in .env")
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}/stream?output_format=mp3_44100_128"
    req = urllib.request.Request(
        url,
        method="POST",
        headers={"xi-api-key": api_key, "Content-Type": "application/json"},
        data=json.dumps(
            {
                "text": text,
                "model_id": "eleven_turbo_v2_5",
                "voice_settings": {"stability": 0.5, "similarity_boost": 0.7},
            }
        ).encode("utf-8"),
    )
    with urllib.request.urlopen(req, timeout=600) as r:
        out_wav.write_bytes(r.read())


# ---------------------------------------------------------------------------
# Provider: Kokoro (local ONNX)
# ---------------------------------------------------------------------------

_kokoro = None


def tts_kokoro(text: str, voice: str, out_wav: Path) -> None:
    global _kokoro
    try:
        if _kokoro is None:
            from kokoro_onnx import Kokoro  # type: ignore

            model_path = os.environ.get("KOKORO_MODEL", "kokoro-v0_19.onnx")
            voices_path = os.environ.get("KOKORO_VOICES", "voices.bin")
            _kokoro = Kokoro(model_path, voices_path)
        import soundfile as sf  # type: ignore

        samples, sr = _kokoro.create(text, voice=voice, speed=1.0, lang="en-us")
        sf.write(str(out_wav), samples, sr)
    except ImportError as e:
        raise SystemExit(
            "kokoro provider needs `pip install kokoro-onnx soundfile` and the "
            "model files (KOKORO_MODEL, KOKORO_VOICES env vars). " + str(e)
        ) from e


# ---------------------------------------------------------------------------
# Provider: Piper (CLI)
# ---------------------------------------------------------------------------


def tts_piper(text: str, voice_model: str, out_wav: Path) -> None:
    if not shutil.which("piper"):
        raise SystemExit("piper not on PATH. Install via `brew install piper` or upstream.")
    proc = subprocess.run(
        ["piper", "--model", voice_model, "--output_file", str(out_wav)],
        input=text,
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0:
        raise SystemExit(f"piper failed: {proc.stderr}")


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def _split_for_tts(text: str, max_chars: int = 1800) -> list[str]:
    """Split text on sentence boundaries so each chunk <= max_chars."""
    import re as _re
    sentences = _re.split(r"(?<=[.!?])\s+", text.strip())
    chunks: list[str] = []
    buf = ""
    for s in sentences:
        if not s:
            continue
        if len(buf) + len(s) + 1 <= max_chars:
            buf = (buf + " " + s).strip()
        else:
            if buf:
                chunks.append(buf)
            if len(s) <= max_chars:
                buf = s
            else:
                # very long single sentence — hard-split on commas
                parts = s.split(", ")
                cur = ""
                for p in parts:
                    if len(cur) + len(p) + 2 <= max_chars:
                        cur = (cur + ", " + p).strip(", ")
                    else:
                        if cur:
                            chunks.append(cur)
                        cur = p
                if cur:
                    chunks.append(cur)
                buf = ""
    if buf:
        chunks.append(buf)
    return chunks


def tts_deepgram(text: str, voice_id: str, out_wav: Path) -> None:
    """Deepgram Aura TTS. voice_id is e.g. 'aura-orion-en'."""
    api_key = os.environ.get("DEEPGRAM_API_KEY")
    if not api_key:
        raise SystemExit("DEEPGRAM_API_KEY not set in .env")

    model = voice_id or "aura-asteria-en"
    chunks = _split_for_tts(text)
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        parts: list[Path] = []
        for i, chunk in enumerate(chunks):
            url = f"https://api.deepgram.com/v1/speak?model={urllib.parse.quote(model)}&encoding=linear16&sample_rate=24000&container=wav"
            req = urllib.request.Request(
                url,
                method="POST",
                headers={
                    "Authorization": f"Token {api_key}",
                    "Content-Type": "application/json",
                },
                data=json.dumps({"text": chunk}).encode("utf-8"),
            )
            chunk_wav = td_path / f"dg_{i:03d}.wav"
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    chunk_wav.write_bytes(r.read())
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", "replace")
                raise SystemExit(f"Deepgram {e.code}: {body}") from e
            parts.append(chunk_wav)

        if len(parts) == 1:
            shutil.move(parts[0], out_wav)
        else:
            # concat with ffmpeg
            list_file = td_path / "concat.txt"
            list_file.write_text("\n".join(f"file '{p.resolve()}'" for p in parts))
            subprocess.run(
                [FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
                 "-f", "concat", "-safe", "0", "-i", str(list_file),
                 "-c", "copy", str(out_wav)],
                check=True,
            )


import urllib.error  # noqa: E402  (HTTPError handling in tts_deepgram)
import urllib.parse  # noqa: E402  (urlencode in tts providers)
import urllib.request  # noqa: E402  (urlopen/Request in tts providers; was loaded only transitively)


def tts_say(text: str, voice_id: str, out_wav: Path) -> None:
    """macOS built-in `say` — useful for end-to-end smoke testing without API keys."""
    if not shutil.which("say"):
        raise SystemExit("`say` not on PATH (this provider only works on macOS)")
    aiff = out_wav.with_suffix(".aiff")
    voice = voice_id if voice_id else "Daniel"
    subprocess.run(["say", "-v", voice, "-o", str(aiff), text], check=True)
    subprocess.run(
        [FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
         "-i", str(aiff), "-ar", "44100", "-ac", "1", str(out_wav)],
        check=True,
    )
    aiff.unlink(missing_ok=True)


def render_chapter(provider: str, text: str, voice_id: str, out: Path) -> None:
    if provider == "elevenlabs":
        tts_elevenlabs(text, voice_id, out)
    elif provider == "kokoro":
        tts_kokoro(text, voice_id, out)
    elif provider == "piper":
        tts_piper(text, voice_id, out)
    elif provider == "say":
        tts_say(text, voice_id, out)
    elif provider == "deepgram":
        tts_deepgram(text, voice_id, out)
    else:
        raise SystemExit(f"unknown voice provider: {provider!r}")


def probe_duration(path: Path) -> float:
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        text=True,
    ).strip()
    return float(out or 0)


def concat_with_silence(parts: list[Path], pauses_ms: list[int], out_mp3: Path) -> None:
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        silences = []
        for i, ms in enumerate(pauses_ms):
            sp = td_path / f"sil_{i:03d}.wav"
            subprocess.run(
                [
                    FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i",
                    "anullsrc=channel_layout=mono:sample_rate=44100",
                    "-t", f"{ms/1000:.3f}", str(sp),
                ],
                check=True,
            )
            silences.append(sp)

        list_file = td_path / "concat.txt"
        lines = []
        for i, p in enumerate(parts):
            lines.append(f"file '{p.resolve()}'")
            if i < len(silences):
                lines.append(f"file '{silences[i].resolve()}'")
        list_file.write_text("\n".join(lines))
        subprocess.run(
            [FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
             "-f", "concat", "-safe", "0", "-i", str(list_file),
             "-c:a", "libmp3lame", "-b:a", "192k", str(out_mp3)],
            check=True,
        )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("script_json", type=Path)
    ap.add_argument("--config", type=Path, required=True)
    ap.add_argument("--out", type=Path, default=Path("voiceovers"))
    args = ap.parse_args()

    load_dotenv_safe(Path(__file__).parent / ".env")
    channel = yaml.safe_load(args.config.read_text())
    script = json.loads(args.script_json.read_text())

    provider = channel["narration"]["voice_provider"]
    voice_id = channel["narration"]["voice_id"]
    pause_para_ms = int(channel["narration"].get("pause_after_paragraph_ms", 700))

    slug = channel["channel"]["slug"]
    base = args.script_json.stem
    out_dir = args.out / slug
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"[voice_gen] provider={provider}  voice={voice_id}  chapters={len(script['chapters'])}")

    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        parts: list[Path] = []
        timings: list[dict] = []
        cumulative_s = 0.0

        chapters_with_cta = list(script["chapters"])
        if script.get("cta", {}).get("narration"):
            chapters_with_cta.append(
                {
                    "index": "cta",
                    "title": "CTA",
                    "narration": script["cta"]["narration"],
                }
            )

        for ch in chapters_with_cta:
            wav = td_path / f"ch_{ch['index']}.wav"
            render_chapter(provider, ch["narration"], voice_id, wav)
            dur = probe_duration(wav)
            timings.append(
                {
                    "index": ch["index"],
                    "title": ch.get("title", ""),
                    "start_s": round(cumulative_s, 3),
                    "duration_s": round(dur, 3),
                    "broll_cues": ch.get("broll_cues", []),
                }
            )
            cumulative_s += dur + (pause_para_ms / 1000.0)
            parts.append(wav)

        pauses = [pause_para_ms] * (len(parts) - 1)
        out_mp3 = out_dir / f"{base}.mp3"
        concat_with_silence(parts, pauses, out_mp3)

    timing_path = out_dir / f"{base}.timing.json"
    timing_path.write_text(json.dumps({"chapters": timings, "total_s": cumulative_s}, indent=2))

    print(f"Voiceover → {out_mp3}")
    print(f"Timing    → {timing_path}")
    print(f"Total     → {cumulative_s/60:.1f} min")
    return 0


if __name__ == "__main__":
    sys.exit(main())
