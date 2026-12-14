"""Disclaimer and sources cards for researched videos, plus the description text. Pure functions."""

from video_studio.research.factsheet import FactSheet
from video_studio.research.sources import Source
from video_studio.timeline import Card, Timeline

DISCLAIMER = "Educational only. Not medical advice."
GENERAL_SOURCES_FOOTER = "Cited sources — full references in the description."
DISCLAIMER_MS = 4000
SOURCES_CARD_MS = 4000
MAX_CARD_SOURCES = 8
# Studies first on the card: several FDA application numbers per drug would otherwise fill it.
_CARD_ORDER = {
    "pubmed": 0,
    "openalex": 0,
    "crossref": 0,
    "trial": 1,
    "web_page": 2,
    "feed_entry": 2,
    "fda_label": 3,
    "fda_search": 4,
    "fda_approval": 5,
}


def source_label(s: Source) -> str:
    if s.kind == "pubmed":
        author = s.short_author()
        base = f"{author}, " if author else ""
        label = f"{base}{s.id.replace('PMID:', 'PubMed ')}"
    elif s.kind in ("openalex", "crossref"):
        author = s.short_author()
        study = (s.study or s.title)[:60]
        label = f"{author} — {study}" if author else study
    elif s.kind in ("web_page", "feed_entry"):
        author = s.short_author()
        title = (s.study or s.title)[:60]
        label = f"{author} — {title}" if author else title
    elif s.kind == "trial":
        label = f"ClinicalTrials.gov {s.id}"
    elif s.kind == "fda_approval":
        label = f"FDA {s.id.removeprefix('FDA:')}"
    elif s.kind == "fda_label":
        label = "FDA drug label"
    else:
        label = "openFDA search (no approval found)"
    return f"{label} ({s.year})" if s.year else label


def cited_sources(sheet: FactSheet, claim_ids: list[list[str]]) -> list[Source]:
    """Sources behind the claims the final script actually cites, in order of first use."""
    ids = sheet.cited_source_ids([cid for row in claim_ids for cid in row])
    return [sheet.sources[i] for i in ids if i in sheet.sources]


def add_research_cards(tl: Timeline, sources: list[Source], *, domain: str = "medical") -> Timeline:
    """Extend the timeline with a closing sources card (and opening medical disclaimer for medical topics)."""
    visuals = tl.visuals()
    last = visuals[-1]
    duration = tl.duration_ms + SOURCES_CARD_MS
    items = [
        item.model_copy(update={"duration_ms": item.duration_ms + SOURCES_CARD_MS}) if item is last else item
        for item in tl.items
    ]
    ordered = sorted(sources, key=lambda s: _CARD_ORDER.get(s.kind, 9))
    shown = [source_label(s) for s in ordered[:MAX_CARD_SOURCES]]
    if len(sources) > MAX_CARD_SOURCES:
        shown.append(f"+{len(sources) - MAX_CARD_SOURCES} more in the description")
    if domain == "medical":
        items.append(
            Card(role="disclaimer", heading=DISCLAIMER, start_ms=0, duration_ms=min(DISCLAIMER_MS, tl.duration_ms))
        )
    footer = DISCLAIMER if domain == "medical" else GENERAL_SOURCES_FOOTER
    items.append(
        Card(
            role="sources",
            heading="Sources",
            lines=shown,
            footer=footer,
            start_ms=tl.duration_ms,
            duration_ms=SOURCES_CARD_MS,
        )
    )
    return Timeline.model_validate(
        {**tl.model_dump(), "duration_ms": duration, "items": [i.model_dump() for i in items]}
    )


def description(title: str, sheet: FactSheet, sources: list[Source]) -> str:
    if sheet.domain == "general":
        lines = [title, "", "Sources:"]
        for s in sources:
            author_str = f" — {', '.join(s.authors[:3])}" if s.authors else ""
            year_str = f" ({s.year})" if s.year else ""
            lines.append(f"- {s.title}{author_str}{year_str}: {s.url}")
        return "\n".join(lines).strip() + "\n"
    lines = [title, "", DISCLAIMER + " Talk to a qualified clinician about any health decision.", ""]
    for r in sheet.regulatory:
        status = "FDA-approved" if r.fda_status == "approved" else "not FDA-approved"
        lines.append(f"Regulatory status: {r.subject} is {status} (source: openFDA).")
    lines += ["", "Sources:"]
    lines += [f"- {source_label(s)}: {s.title} {s.url}" for s in sources]
    return "\n".join(lines).strip() + "\n"
