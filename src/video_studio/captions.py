"""Caption cue planning and SRT/VTT/ASS export and parsing."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

MAX_WORDS = 4
MIN_CUE_MS = 300


@dataclass(frozen=True)
class Cue:
    text: str
    start_ms: int
    duration_ms: int
    # (word, start_ms, end_ms) per word when speech recognition timed them; None means estimate from the cue.
    words: tuple[tuple[str, int, int], ...] | None = None


def chunk_words(sentence: str, max_words: int = MAX_WORDS) -> list[str]:
    words = sentence.split()
    if not words:
        return []
    n = -(-len(words) // max_words)
    size = -(-len(words) // n)  # balanced chunks, never a 1-word tail when avoidable
    return [" ".join(words[i : i + size]) for i in range(0, len(words), size)]


def _weight(text: str) -> int:
    return max(1, len(re.sub(r"[^\w]", "", text)))


def cues_for_sentence(sentence: str, start_ms: int, duration_ms: int, max_words: int = MAX_WORDS) -> list[Cue]:
    """Split one spoken sentence into cues; time is shared by character weight.

    Cues are contiguous and exactly cover [start_ms, start_ms + duration_ms).
    """
    chunks = chunk_words(sentence, max_words)
    if not chunks:
        return []
    weights = [_weight(c) for c in chunks]
    total = sum(weights)
    cues: list[Cue] = []
    cursor = start_ms
    acc = 0
    for chunk, w in zip(chunks, weights, strict=True):
        acc += w
        end = start_ms + round(duration_ms * acc / total)
        cues.append(Cue(chunk, cursor, max(1, end - cursor)))
        cursor = end
    return cues


def merge_short(cues: list[Cue], min_ms: int = MIN_CUE_MS) -> list[Cue]:
    out: list[Cue] = []
    for cue in cues:
        if out and cue.duration_ms < min_ms and out[-1].start_ms + out[-1].duration_ms == cue.start_ms:
            prev = out.pop()
            cue = Cue(f"{prev.text} {cue.text}", prev.start_ms, prev.duration_ms + cue.duration_ms)
        out.append(cue)
    return out


def srt_timestamp(ms: int) -> str:
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def to_srt(cues: list[Cue]) -> str:
    blocks = [
        f"{i}\n{srt_timestamp(c.start_ms)} --> {srt_timestamp(c.start_ms + c.duration_ms)}\n{c.text}\n"
        for i, c in enumerate(cues, start=1)
    ]
    return "\n".join(blocks)


def vtt_timestamp(ms: int) -> str:
    return srt_timestamp(ms).replace(",", ".")


def _vtt_text(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def to_vtt(cues: Sequence[Cue]) -> str:
    blocks = [
        f"{vtt_timestamp(c.start_ms)} --> {vtt_timestamp(c.start_ms + c.duration_ms)}\n{_vtt_text(c.text)}\n"
        for c in cues
    ]
    return "WEBVTT\n\n" + "\n".join(blocks)


def ass_timestamp(ms: int) -> str:
    """ASS timestamp H:MM:SS.cs (centiseconds)."""
    ms = max(0, int(ms))
    cs = round(ms / 10)
    s, cs = divmod(cs, 100)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _ass_text(text: str) -> str:
    escaped = text.replace("\\", r"\\").replace("{", r"\{").replace("}", r"\}")
    return escaped.replace("\r\n", "\n").replace("\n", r"\N")


def to_ass(
    cues: Sequence[Cue],
    *,
    title: str = "Video Studio Subtitles",
    width: int = 1080,
    height: int = 1920,
    language: str | None = None,
    font_name: str | None = None,
    font_size: int = 64,
    bilingual_cues: Sequence[Cue] | None = None,
) -> str:
    """Export cues as an Advanced SubStation Alpha (ASS v4+) subtitle script."""
    from video_studio.text_shaping import font_family_for_language

    family = font_name or font_family_for_language(language)
    secondary_size = max(24, round(font_size * 0.78))
    header = "\n".join(
        [
            "[Script Info]",
            f"Title: {title}",
            "ScriptType: v4.00+",
            f"PlayResX: {width}",
            f"PlayResY: {height}",
            "WrapStyle: 0",
            "ScaledBorderAndShadow: yes",
            "",
            "[V4+ Styles]",
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
            "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
            "Alignment, MarginL, MarginR, MarginV, Encoding",
            f"Style: Default,{family},{font_size},&H00FFFFFF,&H0000FFFF,&H00000000,&H80000000,"
            f"-1,0,0,0,100,100,0,0,1,3,1,2,48,48,96,1",
            f"Style: Secondary,{family},{secondary_size},&H00D8E2F0,&H0000FFFF,&H00000000,&H80000000,"
            f"0,0,0,0,100,100,0,0,1,2,1,2,48,48,42,1",
            "",
            "[Events]",
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
        ]
    )
    events: list[str] = []
    for cue in cues:
        start = ass_timestamp(cue.start_ms)
        end = ass_timestamp(cue.start_ms + max(1, cue.duration_ms))
        events.append(f"Dialogue: 0,{start},{end},Default,,0,0,0,,{_ass_text(cue.text)}")
    if bilingual_cues:
        for cue in bilingual_cues:
            start = ass_timestamp(cue.start_ms)
            end = ass_timestamp(cue.start_ms + max(1, cue.duration_ms))
            events.append(f"Dialogue: 0,{start},{end},Secondary,,0,0,0,,{_ass_text(cue.text)}")
    return header + "\n" + "\n".join(events) + ("\n" if events else "")


_TS_RE = re.compile(
    r"(?:(?P<h>\d{1,2}):)?(?P<m>\d{2}):(?P<s>\d{2})[.,](?P<ms>\d{1,3})\s*-->\s*"
    r"(?:(?P<h2>\d{1,2}):)?(?P<m2>\d{2}):(?P<s2>\d{2})[.,](?P<ms2>\d{1,3})"
)


def _to_ms(h: str | None, m: str, s: str, frac: str) -> int:
    ms = int(frac.ljust(3, "0")[:3])
    return (int(h or 0) * 3600 + int(m) * 60 + int(s)) * 1000 + ms


def parse_srt(content: str) -> list[Cue]:
    """Parse SRT subtitle text into Cue objects."""
    cues: list[Cue] = []
    normalized = content.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    for block in re.split(r"\n{2,}", normalized.strip()):
        lines = [line.strip() for line in block.split("\n") if line.strip()]
        if not lines:
            continue
        ts_idx = next((i for i, line in enumerate(lines) if "-->" in line), None)
        if ts_idx is None:
            continue
        match = _TS_RE.search(lines[ts_idx])
        if not match:
            continue
        start_ms = _to_ms(match.group("h"), match.group("m"), match.group("s"), match.group("ms"))
        end_ms = _to_ms(match.group("h2"), match.group("m2"), match.group("s2"), match.group("ms2"))
        text = "\n".join(lines[ts_idx + 1 :]).strip()
        if text:
            cues.append(Cue(text=text, start_ms=start_ms, duration_ms=max(1, end_ms - start_ms)))
    return cues


def parse_vtt(content: str) -> list[Cue]:
    """Parse WebVTT subtitle text into Cue objects."""
    cleaned = content.lstrip("\ufeff")
    if cleaned.upper().startswith("WEBVTT"):
        parts = cleaned.split("\n", 1)
        cleaned = parts[1] if len(parts) > 1 else ""
    cues = parse_srt(cleaned)
    return [
        Cue(
            text=c.text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&"),
            start_ms=c.start_ms,
            duration_ms=c.duration_ms,
            words=c.words,
        )
        for c in cues
    ]


def export_subtitles(cues: Sequence[Cue], fmt: str, **kwargs) -> str:
    """Export cues in 'srt', 'vtt', or 'ass' format."""
    kind = fmt.lower().strip()
    if kind == "srt":
        return to_srt(list(cues))
    if kind == "vtt":
        return to_vtt(cues)
    if kind == "ass":
        return to_ass(cues, **kwargs)
    raise ValueError(f"unknown subtitle format {fmt!r}; choose srt, vtt, or ass")
