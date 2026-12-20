"""Serialize the words of a Studio cut as a downloadable transcript."""

from __future__ import annotations

import html
import io
import math
import re
import zipfile
from collections import defaultdict, deque
from collections.abc import Sequence
from itertools import groupby
from operator import itemgetter
from typing import Literal

from video_studio.edit_ops import Word
from video_studio.studio import transcript

MEDIA_TYPES = {
    "txt": "text/plain",
    "markdown": "text/markdown",
    "html": "text/html",
    "rtf": "application/rtf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "srt": "application/x-subrip",
}
_INVALID_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff\ufffe\uffff]")
_MARKDOWN = re.compile(r"([\\`*_{}\[\]()#+.!|~:=\-])")
_WORD_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _milliseconds(seconds: float) -> int:
    if not math.isfinite(seconds) or not math.isfinite(seconds * 1000):
        raise ValueError("timecodes must have finite millisecond values")
    return round(seconds * 1000)


def _clock(ms: int) -> str:
    seconds, millis = divmod(abs(ms), 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    sign = "-" if ms < 0 else ""
    return f"[{sign}{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}]"


SpeakerMode = Literal["off", "changes", "every_paragraph"]


def _paragraphs(
    turns, interval: int | None, on_paragraphs: bool, on_speakers: bool, mode: SpeakerMode, offset: int, markers
):
    previous_bucket = None
    output = []
    pending = deque(markers)
    for speaker, words in turns:
        for i, paragraph in enumerate(transcript.paragraphs(words)):
            changed = speaker is not None and i == 0
            marked = []
            for j, word in enumerate(paragraph):
                while pending and pending[0][0] <= word.start_ms:
                    if marked:
                        output.append(" ".join(marked))
                        marked.clear()
                    output.append(pending.popleft()[1])
                bucket = word.start_ms // interval if interval else None
                starts_paragraph = not marked
                if (
                    (starts_paragraph and on_paragraphs)
                    or (j == 0 and on_speakers and changed)
                    or (interval and bucket != previous_bucket)
                ):
                    marked.append(_clock(word.start_ms + offset))
                if speaker is not None and (
                    mode == "every_paragraph" and starts_paragraph or mode == "changes" and j == 0 and changed
                ):
                    marked.append(f"Speaker {speaker + 1}:")
                marked.append(word.text)
                previous_bucket = bucket
            output.append(" ".join(marked))
    output.extend(line for _, line in pending)
    return output


def _subtitle_markers(markers, offset: int, duration_ms: int | None):
    """Display point markers for at most two seconds, clipped to the next point and composition end."""
    groups = [
        (ms, "\n".join(html.escape(line, quote=False) for _, line in group))
        for ms, group in groupby(markers, itemgetter(0))
    ]
    windows = []
    for i, (ms, text) in enumerate(groups):
        end = ms + 2000
        if i + 1 < len(groups):
            end = min(end, groups[i + 1][0])
        if duration_ms is not None:
            end = min(end, duration_ms)
        start = max(0, ms + offset)
        if start < end + offset:
            windows.append((start, end + offset, text))
    return windows


def _overlay_subtitles(markers, speech):
    """Emit one cue per active time span, in marker-then-speech order, without hiding spoken captions."""
    events = defaultdict(list)
    entries = [*markers, *speech]
    for i, (start, end, _) in enumerate(entries):
        events[start].append((i, True))
        events[end].append((i, False))
    result = []
    active = set()
    previous = 0
    for ms, changes in sorted(events.items()):
        if active and previous < ms:
            result.append((previous, ms, "\n".join(entries[i][2] for i in sorted(active))))
        for i, start in changes:
            if start:
                active.add(i)
            else:
                active.discard(i)
        previous = ms
    return result


def _subtitles(turns, mode: SpeakerMode, offset: int, markers, duration_ms: int | None) -> bytes:
    blocks = []
    for speaker, words in turns:
        shifted = [
            Word(html.escape(w.text, quote=False), max(0, w.start_ms + offset), w.end_ms + offset)
            for w in words
            if w.end_ms + offset > 0
        ]
        for i, (start, end, text) in enumerate(transcript.cues(shifted)):
            if speaker is not None and (mode == "every_paragraph" or mode == "changes" and i == 0):
                text = f"Speaker {speaker + 1}: {text}"
            blocks.append((start, end, text))
    windows = _subtitle_markers(markers, offset, duration_ms)
    if windows:
        blocks = _overlay_subtitles(windows, blocks)
    return transcript.srt_from_cues(blocks).encode()


def _rtf_text(text: str) -> str:
    escaped = []
    for char in text:
        if char.isascii():
            escaped.append("\\" + char if char in "\\{}" else char)
            continue
        units = char.encode("utf-16-le")
        for i in range(0, len(units), 2):
            number = int.from_bytes(units[i : i + 2], "little", signed=True)
            escaped.append(f"\\u{number}?")
    return "".join(escaped)


def _docx(paragraphs: list[str]) -> bytes:
    content_types = (
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>'
    )
    relationships = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Target="word/document.xml" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"/></Relationships>'
    )
    body = "".join(f"<w:p><w:r><w:t>{html.escape(p, quote=False)}</w:t></w:r></w:p>" for p in paragraphs)
    document = f'<w:document xmlns:w="{_WORD_NS}"><w:body>{body or "<w:p/>"}<w:sectPr/></w:body></w:document>'
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path, xml in (
            ("[Content_Types].xml", content_types),
            ("_rels/.rels", relationships),
            ("word/document.xml", document),
        ):
            # ZipInfo's fixed date makes the same transcript reproducible across downloads.
            archive.writestr(zipfile.ZipInfo(path), xml, compress_type=zipfile.ZIP_DEFLATED)
    return result.getvalue()


def render_document(
    words: Sequence[Word],
    fmt: str,
    *,
    speaker_labels: Sequence[int] | None = None,
    speaker_mode: SpeakerMode = "changes",
    on_speakers: bool = False,
    frequency_seconds: float | None = None,
    on_paragraphs: bool = False,
    offset_seconds: float = 0.0,
    markers: Sequence[tuple[int, str]] = (),
    include_markers: bool = False,
    on_markers: bool = False,
    duration_ms: int | None = None,
) -> tuple[bytes, str]:
    """Return file bytes and MIME type for words in playback order, already retimed for the target cut.

    Document labels use the first word in each requested interval or paragraph. Offset shifts displayed times.
    SRT uses Studio's normal cues and shifts the subtitle clock by the offset. Negative cue times clip to zero.
    """
    if fmt not in MEDIA_TYPES:
        raise ValueError(f"unknown transcript format: {fmt}")
    offset = _milliseconds(offset_seconds)
    interval = None
    if frequency_seconds is not None:
        if frequency_seconds <= 0:
            raise ValueError("frequency_seconds must be positive")
        interval = max(1, _milliseconds(frequency_seconds))
    if speaker_labels is not None and len(speaker_labels) != len(words):
        raise ValueError("speaker labels must match the words")
    clean = []
    split_speakers = speaker_labels is not None and (speaker_mode != "off" or on_speakers)
    for index, word in enumerate(words):
        text = " ".join(_INVALID_TEXT.sub("\ufffd", word.text).split())
        if text:
            speaker = speaker_labels[index] if split_speakers else None
            clean.append((speaker, Word(text, word.start_ms, word.end_ms)))
    turns = ((speaker, [word for _, word in group]) for speaker, group in groupby(clean, key=itemgetter(0)))
    marker_lines = []
    if include_markers or on_markers:
        for ms, label in sorted(markers, key=itemgetter(0)):
            parts = [_clock(ms + offset)] if on_markers else []
            if include_markers:
                parts.append("[Marker] " + " ".join(_INVALID_TEXT.sub("\ufffd", label).split()))
            marker_lines.append((ms, " ".join(parts)))
    if fmt == "srt":
        return _subtitles(turns, speaker_mode, offset, marker_lines, duration_ms), MEDIA_TYPES[fmt]

    paragraphs = _paragraphs(turns, interval, on_paragraphs, on_speakers, speaker_mode, offset, marker_lines)
    if fmt == "docx":
        return _docx(paragraphs), MEDIA_TYPES[fmt]
    if fmt == "html":
        body = "".join(f"<p>{html.escape(p, quote=False)}</p>" for p in paragraphs)
        text = (
            '<!doctype html><html><head><meta charset="utf-8"><title>Transcript</title></head>'
            f"<body>{body}</body></html>"
        )
    elif fmt == "rtf":
        body = "\\par\n".join(_rtf_text(p) for p in paragraphs)
        text = "{\\rtf1\\ansi\\uc1 " + body + "}"
    else:
        if fmt == "markdown":
            paragraphs = [html.escape(_MARKDOWN.sub(r"\\\1", p), quote=False) for p in paragraphs]
        text = "\n\n".join(paragraphs) + ("\n" if paragraphs else "")
    return text.encode(), MEDIA_TYPES[fmt]
