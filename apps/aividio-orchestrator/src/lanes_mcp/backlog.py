"""Backlog approval markers (spec 5.5): an item may only be launched when it carries
`[approved YYYY-MM-DD]` in its backlog section, or the Todoist label `approved`."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime

APPROVAL_MARKER = re.compile(r"\[approved\s+(\d{4}-\d{2}-\d{2})\]", re.IGNORECASE)
HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
TODOIST_APPROVED_LABEL = "approved"


def parse_approval_marker(text: str | None) -> date | None:
    if not text:
        return None
    m = APPROVAL_MARKER.search(text)
    if not m:
        return None
    try:
        return date.fromisoformat(m.group(1))
    except ValueError:
        return None


def _split_source(source: str) -> tuple[str, str | None]:
    path, sep, anchor = source.partition("#")
    return path, (anchor or None) if sep else None


def _anchor_matches(title: str, anchor: str) -> bool:
    needle = anchor.strip().lstrip("#")
    return bool(re.search(rf"(?<![\w-]){re.escape(needle)}(?![\w-])", title, re.IGNORECASE))


def section_for_anchor(text: str, anchor: str | None) -> str | None:
    """Return the markdown section for `anchor` (`T4` or `#T4`), up to the next same-or-higher heading."""
    if not anchor:
        return text
    level = None
    captured: list[str] = []
    for line in text.splitlines(keepends=True):
        m = HEADING.match(line)
        if m:
            depth = len(m.group(1))
            if level is not None and depth <= level:
                break
            if level is None and _anchor_matches(m.group(2), anchor):
                level = depth
        if level is not None:
            captured.append(line)
    return "".join(captured) if level is not None else None


def approval_for(
    source: str,
    backlog_text: str | None = None,
    labels: list[str] | None = None,
    today: date | None = None,
) -> date | None:
    """Approval date for a backlog item, or None. The marker is scoped to the item's section."""
    if TODOIST_APPROVED_LABEL in {str(label).strip().lower() for label in labels or []}:
        return today or datetime.now(UTC).date()
    if backlog_text is None:
        return None
    _, anchor = _split_source(source)
    section = section_for_anchor(backlog_text, anchor)
    return parse_approval_marker(section)
