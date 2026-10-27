# Sentence splitting adapted from MoneyPrinterTurbo (https://github.com/harry0703/MoneyPrinterTurbo,
# commit 6992380c5e82, app/utils/utils.py::split_string_by_punctuations and app/models/const.py::PUNCTUATIONS).
# Copyright (c) 2024 Harry. MIT License; full notice in THIRD_PARTY_NOTICES.md.
# Changes: splits narration into sentences (not subtitle phrases), keeps the closing mark for TTS, splits on
# clause marks only when a sentence is too long for one scene, and adds a provider for user-supplied scripts.
"""User-supplied narration scripts: split into one sentence per scene."""

import re

from video_studio.providers.base import ProviderError, Script

SENTENCE_END = frozenset(".!?…。！？؟")
CLAUSE_MARKS = frozenset(",;:、，；：،؛")
MAX_SCRIPT_CHARS = 5000
MIN_SCRIPT_CHARS = 20
MAX_SENTENCES = 40
MAX_SENTENCE_CHARS = 300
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


def validate_script(text: str) -> list[str]:
    """The sentences of a user script, or ValueError with a message fit for an API client."""
    stripped = text.strip()
    if len(stripped) < MIN_SCRIPT_CHARS:
        raise ValueError(f"script must have at least {MIN_SCRIPT_CHARS} characters")
    if len(stripped) > MAX_SCRIPT_CHARS:
        raise ValueError(f"script must have at most {MAX_SCRIPT_CHARS} characters")
    sentences = split_sentences(stripped)
    if not sentences:
        raise ValueError("script has no sentences")
    if len(sentences) > MAX_SENTENCES:
        raise ValueError(f"script has {len(sentences)} sentences; the limit is {MAX_SENTENCES}")
    return sentences


class CustomScriptProvider:
    """Returns the user's own script. The topic is the title and the footage search term."""

    name = "custom"

    def __init__(self, text: str) -> None:
        self._text = text

    def generate(self, topic: str) -> Script:
        try:
            sentences = validate_script(self._text)
        except ValueError as exc:
            raise ProviderError(str(exc), retryable=False) from exc
        title = " ".join(topic.split())[:120] or sentences[0][:120]
        return Script(title=title, sentences=sentences, search_terms=[title])
