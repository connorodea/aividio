"""Offline providers: no network, no credentials, byte-for-byte reproducible.

These back the deterministic test mode and are also usable in production
as a zero-cost fallback.
"""

import hashlib
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

from video_studio.providers.base import MediaResult, ProviderError, Script
from video_studio.timeline import Provenance


def _seed(text: str) -> int:
    return int.from_bytes(hashlib.sha256(text.encode()).digest()[:8], "big")


# Opening and closing lines per script style; the fixed middle stays the same.
_STYLE_LINES = {
    "listicle": ("Here are three things to know about {s}.", "That is the list on {s}. Which one will you try?"),
    "story": (
        "This is the story of how one person discovered {s}.",
        "And that is how {s} changed everything for them.",
    ),
    "how-to": ("Here is how to get started with {s}, step by step.", "Follow those steps and {s} gets easier."),
    "news": ("Here is the latest on {s}.", "That is where {s} stands today."),
    "motivational": ("You are closer to {s} than you think.", "Start with {s} today. You can do this."),
}


class DeterministicScriptProvider:
    """Builds a structured explainer script from the topic with fixed templates."""

    name = "deterministic"

    def generate(self, topic: str, style: str | None = None) -> Script:
        topic = re.sub(r"\s+", " ", topic).strip().rstrip(".?!")
        if not topic:
            raise ProviderError("empty topic", retryable=False)
        subject = topic[0].lower() + topic[1:] if topic[:2] != topic[:2].upper() else topic
        sentences = [
            f"Here is what you need to know about {subject}.",
            f"First, {subject} matters more than most people think.",
            "Second, small changes add up quickly when you apply them every day.",
            "Third, the people who win are the ones who start before they feel ready.",
            f"So pick one idea about {subject} and try it today.",
            "Follow for more short explainers like this one.",
        ]
        if style:
            opening, closing = _STYLE_LINES[style]
            sentences[0], sentences[4] = opening.format(s=subject), closing.format(s=subject)
        words = [w for w in re.findall(r"[A-Za-z][A-Za-z'-]+", topic) if len(w) > 3]
        terms = list(dict.fromkeys(w.lower() for w in words))[:4] or ["abstract"]
        return Script(title=topic[:120], sentences=sentences, search_terms=terms)


_PALETTES = [
    ((20, 33, 61), (252, 163, 17)),
    ((15, 76, 92), (255, 210, 120)),
    ((44, 16, 77), (236, 72, 153)),
    ((6, 47, 39), (110, 231, 183)),
    ((30, 27, 75), (96, 165, 250)),
    ((69, 10, 10), (251, 146, 60)),
]


class ProceduralMediaProvider:
    """Generates an original abstract background image per scene.

    Output is a function of (query, index, size) only, so renders are reproducible
    and the asset carries no third-party license.
    """

    name = "procedural"

    def fetch(self, query: str, index: int, out_dir: Path, width: int, height: int) -> MediaResult:
        seed = _seed(f"{query}|{index}|{width}x{height}")
        top, accent = _PALETTES[seed % len(_PALETTES)]
        # Render 20% larger so the zoom motion never exposes the edge.
        w, h = int(width * 1.2) // 2 * 2, int(height * 1.2) // 2 * 2
        img = Image.new("RGB", (w, h), top)
        draw = ImageDraw.Draw(img)
        for y in range(h):
            t = y / (h - 1)
            draw.line([(0, y), (w, y)], fill=tuple(int(top[c] * (1 - t * 0.6)) for c in range(3)))
        blobs = Image.new("RGB", (w, h), (0, 0, 0))
        bd = ImageDraw.Draw(blobs)
        for k in range(5):
            s = (seed >> (k * 9)) & 0x1FF
            cx, cy = (s * 37 + k * 211) % w, (s * 53 + k * 389) % h
            r = int(min(w, h) * (0.18 + (s % 40) / 200))
            bd.ellipse([cx - r, cy - r, cx + r, cy + r], fill=accent)
        blobs = blobs.filter(ImageFilter.GaussianBlur(radius=min(w, h) // 9))
        img = Image.blend(img, Image.composite(blobs, img, blobs.convert("L")), 0.55)
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"procedural_{index:02d}_{seed & 0xFFFFFFFF:08x}.png"
        img.save(path, format="PNG", optimize=False)
        return MediaResult(
            path=path,
            kind="image",
            provenance=Provenance(source="procedural", license="original work (generated)"),
        )


class EspeakTTS:
    """eSpeak NG (GPL-3.0) invoked as a separate program; its output audio is not covered by the GPL."""

    name = "espeak"

    def __init__(self, voice: str = "en-us", words_per_minute: int = 165) -> None:
        self.voice = voice
        self.wpm = words_per_minute
        self.binary = shutil.which("espeak-ng")

    def synthesize(self, text: str, out_path: Path) -> Path:
        if not self.binary:
            raise ProviderError("espeak-ng is not installed", retryable=False)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        # espeak-ng cannot open a -w path of about 200 characters or more and still exits 0, so it writes
        # to a short temporary name and the file is moved into place.
        with tempfile.TemporaryDirectory(prefix="vs-espeak-") as tmp:
            short = Path(tmp) / "out.wav"
            cmd = [self.binary, "-v", self.voice, "-s", str(self.wpm), "-w", str(short), "--", text]
            try:
                done = subprocess.run(cmd, check=True, capture_output=True, timeout=60)
            except subprocess.TimeoutExpired as exc:
                raise ProviderError("espeak-ng timed out", retryable=True) from exc
            except subprocess.CalledProcessError as exc:
                raise ProviderError(
                    f"espeak-ng failed: {exc.stderr.decode(errors='replace')[:200]}", retryable=False
                ) from exc
            if not short.is_file() or short.stat().st_size == 0:
                raise ProviderError(
                    f"espeak-ng wrote no audio: {(done.stderr or b'').decode(errors='replace')[:200]}",
                    retryable=False,
                )
            shutil.move(short, out_path)
        return out_path
