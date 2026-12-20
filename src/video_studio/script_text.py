# Sentence splitting adapted from MoneyPrinterTurbo (https://github.com/harry0703/MoneyPrinterTurbo,
# commit 6992380c5e82, app/utils/utils.py::split_string_by_punctuations and app/models/const.py::PUNCTUATIONS).
# Copyright (c) 2024 Harry. MIT License; full notice in THIRD_PARTY_NOTICES.md.
# Changes: splits narration into sentences (not subtitle phrases), keeps the closing mark for TTS, splits on
# clause marks only when a sentence is too long for one scene, and adds a provider for user-supplied scripts.
"""User-supplied narration scripts: scenes, visual notes, pauses, and one narration line per sentence.

Markup (docs/API.md, "Script markup"):
- a blank line starts a new scene; each scene gets one visual and may hold several sentences (a script with no
  blank line keeps one scene per sentence);
- `[a note]` steers that scene's visual (stock search term or image prompt) and is never spoken or captioned;
- `<break 1s>`, `<break 0.5s>` or `<break 500ms>` (at most 5 s) adds that much silence to the narration there.
"""

import re
from dataclasses import dataclass

from video_studio.providers.base import ProviderError, Script

SENTENCE_END = frozenset(".!?…。！？؟")
CLAUSE_MARKS = frozenset(",;:、，；：،؛")
MAX_SCRIPT_CHARS = 5000
MIN_SCRIPT_CHARS = 20
MAX_SENTENCES = 40
LONGFORM_MAX_SCRIPT_CHARS = 40_000
LONGFORM_MAX_SENTENCES = 400
MAX_SENTENCE_CHARS = 300
MAX_BREAK_MS = 5000
MAX_NOTE_CHARS = 200
# A closing quote or bracket belongs to the sentence it ends.
_CLOSERS = frozenset("\"')]}”’»")


def _split(text: str, marks: frozenset[str]) -> list[str]:
    out: list[str] = []
    buf = ""
    for i, char in enumerate(text):
        if char == "\n":
            out.append(buf)
            buf = ""
            continue
        prev = text[i - 1] if i > 0 else ""
        nxt = text[i + 1] if i + 1 < len(text) else ""
        buf += char
        # "2.5" and "1,000" are numbers, not sentence or clause breaks.
        if char in ".," and prev.isdigit() and nxt.isdigit():
            continue
        if char in marks and nxt not in marks and nxt not in _CLOSERS:
            out.append(buf)
            buf = ""
        elif char in _CLOSERS and prev in marks:
            out.append(buf)
            buf = ""
    out.append(buf)
    return [s for s in (" ".join(p.split()) for p in out) if s]


def _hard_wrap(sentence: str) -> list[str]:
    """Last resort for a run-on with no clause marks: break on spaces near the length limit."""
    words, parts, cur = sentence.split(" "), [], ""
    for w in words:
        if cur and len(cur) + 1 + len(w) > MAX_SENTENCE_CHARS:
            parts.append(cur)
            cur = w
        else:
            cur = f"{cur} {w}" if cur else w
    parts.append(cur)
    return [p[:MAX_SENTENCE_CHARS] for p in parts if p]


def split_sentences(text: str) -> list[str]:
    """One narration line per sentence; over-long sentences are cut at clause marks, then at spaces."""
    lines: list[str] = []
    for sentence in _split(text, SENTENCE_END):
        if len(sentence) <= MAX_SENTENCE_CHARS:
            lines.append(sentence)
            continue
        for clause in _split(sentence, CLAUSE_MARKS):
            lines.extend([clause] if len(clause) <= MAX_SENTENCE_CHARS else _hard_wrap(clause))
    # A line with no letters or digits (e.g. a lone "...") has nothing to say.
    return [line for line in lines if re.search(r"\w", line)]


_SCENE_SPLIT = re.compile(r"\n[ \t]*\n")
# A note, a break tag, or a stray bracket / unterminated break (both malformed).
_MARKUP = re.compile(r"\[([^\[\]]*)\]|<break\b([^<>]*)>|[\[\]]|<break\b", re.IGNORECASE)
_BREAK_VALUE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ms|s)\s*/?\s*$", re.IGNORECASE)
_SPACE_BEFORE_MARK = re.compile(r"\s+([.,!?;:…])")


@dataclass(frozen=True)
class Line:
    """One narration line (a sentence, or the part of one before or after a break)."""

    text: str
    scene: int
    pause_ms: int = 0  # extra silence after this line


@dataclass(frozen=True)
class ParsedScript:
    lines: list[Line]
    notes: list[str]  # per scene; "" when the scene has no [note]
    lead_ms: int = 0  # silence before the first line (a break before any words)

    @property
    def sentences(self) -> list[str]:
        return [line.text for line in self.lines]


def _break_ms(body: str, scene: int) -> int:
    m = _BREAK_VALUE.match(body)
    if not m:
        # Names the scene, not the tag: the text inside a break tag is whatever the author typed.
        raise ValueError(f"scene {scene}: bad break; write <break 1s>, <break 0.5s> or <break 500ms>")
    value, unit = float(m.group(1)), m.group(2).lower()
    ms = round(value * 1000) if unit == "s" else round(value)
    if ms <= 0:
        raise ValueError(f"scene {scene}: a break must be longer than 0")
    if ms > MAX_BREAK_MS:
        raise ValueError(f"scene {scene}: a break of {ms} ms is longer than the {MAX_BREAK_MS // 1000} s limit")
    return ms


def _clean(text: str) -> str:
    """Whitespace collapsed; a space (or, after a break, a clause mark) left over by removed markup is dropped."""
    return _SPACE_BEFORE_MARK.sub(r"\1", " ".join(text.split())).lstrip(",;: ")


def _segments(scene_text: str, scene: int) -> tuple[list[tuple[str, int]], str]:
    """(spoken text, break after it in ms) pieces of one scene, and its visual note."""
    notes: list[str] = []
    pieces: list[tuple[str, int]] = []
    buf, pos = "", 0
    for m in _MARKUP.finditer(scene_text):
        buf += scene_text[pos : m.start()]
        pos = m.end()
        mark = m.group(0)
        if mark.startswith("["):
            if m.group(1) is None:
                raise ValueError(f"scene {scene}: [ is never closed with ]")
            note = " ".join(m.group(1).split())
            if not note:
                raise ValueError(f"scene {scene}: empty [] note")
            notes.append(note)
        elif mark == "]":
            raise ValueError(f"scene {scene}: ] has no matching [")
        elif m.group(2) is None:
            raise ValueError(f"scene {scene}: <break is never closed with >")
        else:
            pieces.append((buf, _break_ms(m.group(2), scene)))
            buf = ""
    pieces.append((buf + scene_text[pos:], 0))
    note = "; ".join(notes)
    if len(note) > MAX_NOTE_CHARS:
        raise ValueError(f"scene {scene}: notes are {len(note)} characters; the limit is {MAX_NOTE_CHARS}")
    return pieces, note


def parse_script(
    text: str,
    *,
    max_chars: int = MAX_SCRIPT_CHARS,
    max_sentences: int = MAX_SENTENCES,
) -> ParsedScript:
    """Pure parse of a user script into narration lines, scenes, notes and pauses. ValueError if malformed."""
    stripped = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(stripped) > max_chars:
        raise ValueError(f"script must have at most {max_chars} characters")
    if not split_sentences(_clean(spoken_text(stripped))):
        raise ValueError("script has no sentences")
    lines: list[Line] = []
    notes: list[str] = []
    lead_ms = 0
    for scene_text in _SCENE_SPLIT.split(stripped):
        if not scene_text.strip():
            continue  # several blank lines in a row are one scene break
        scene, number = len(notes), len(notes) + 1
        pieces, note = _segments(scene_text, number)
        start = len(lines)
        for spoken, pause in pieces:
            sentences = split_sentences(_clean(spoken))
            lines.extend(Line(s, scene) for s in sentences)
            if pause:
                if len(lines) > 0:  # a break with no words before it in this piece belongs to the previous line
                    last = lines[-1]
                    lines[-1] = Line(last.text, last.scene, last.pause_ms + pause)
                else:
                    lead_ms += pause
        if len(lines) == start:
            raise ValueError(f"scene {number} has no words to narrate once [notes] and <break> marks are removed")
        notes.append(note)
    if len(notes) == 1:  # no blank lines: every sentence is its own scene, as before scene markup existed
        lines = [Line(line.text, i, line.pause_ms) for i, line in enumerate(lines)]
        notes = notes * len(lines)
    spoken_chars = len(" ".join(line.text for line in lines))
    if spoken_chars < MIN_SCRIPT_CHARS:
        raise ValueError(f"script must have at least {MIN_SCRIPT_CHARS} characters")
    if not lines:
        raise ValueError("script has no sentences")
    if len(lines) > max_sentences:
        raise ValueError(f"script has {len(lines)} sentences; the limit is {max_sentences}")
    return ParsedScript(lines=lines, notes=notes, lead_ms=lead_ms)


def spoken_text(text: str) -> str:
    """The words a script narrates: the script with [notes] removed and <break> marks as spaces.

    An independent reference for checks; parse_script is what the pipeline uses."""
    no_notes = re.sub(r"\[[^\[\]]*\]", "", text)
    return " ".join(re.sub(r"<break\b[^<>]*>", " ", no_notes, flags=re.IGNORECASE).split())


def validate_script(
    text: str,
    *,
    max_chars: int = MAX_SCRIPT_CHARS,
    max_sentences: int = MAX_SENTENCES,
) -> list[str]:
    """The narration lines of a user script, or ValueError with a message fit for an API client."""
    return parse_script(text, max_chars=max_chars, max_sentences=max_sentences).sentences


class CustomScriptProvider:
    """Returns the user's own script. The topic is the title and the footage search term; a scene's [note]
    replaces the search term for that scene."""

    name = "custom"

    def __init__(
        self,
        text: str,
        *,
        max_chars: int = MAX_SCRIPT_CHARS,
        max_sentences: int = MAX_SENTENCES,
    ) -> None:
        self._text = text
        self._max_chars = max_chars
        self._max_sentences = max_sentences

    def generate(self, topic: str, style: str | None = None) -> Script:
        try:
            parsed = parse_script(self._text, max_chars=self._max_chars, max_sentences=self._max_sentences)
        except ValueError as exc:
            raise ProviderError(str(exc), retryable=False) from exc
        title = " ".join(topic.split())[:120] or parsed.sentences[0][:120]
        return Script(
            title=title,
            sentences=parsed.sentences,
            search_terms=[title],
            scenes=[line.scene for line in parsed.lines],
            pauses_ms=[line.pause_ms for line in parsed.lines],
            lead_ms=parsed.lead_ms,
            notes=parsed.notes,
            user_authored=True,
        )
