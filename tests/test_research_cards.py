"""Disclaimer/sources cards: timeline math, validation, SRT text, description, and the rendered PNGs."""

import pytest
from PIL import Image

from tests.test_research_guard import sheet
from video_studio.render import render_card_png
from video_studio.research.cards import (
    DISCLAIMER,
    MAX_CARD_SOURCES,
    SOURCES_CARD_MS,
    add_research_cards,
    cited_sources,
    description,
    source_label,
)
from video_studio.research.sources import Source
from video_studio.timeline import Asset, AudioClip, Caption, Card, Timeline, VisualClip


def timeline() -> Timeline:
    assets = [
        Asset(id="narration", kind="audio", path="a.wav", sha256="x", provenance={"source": "tts", "license": "g"}),
        Asset(id="v0", kind="image", path="0.png", sha256="x", provenance={"source": "p", "license": "g"}),
        Asset(id="v1", kind="image", path="1.png", sha256="x", provenance={"source": "p", "license": "g"}),
    ]
    items = [
        AudioClip(asset_id="narration", start_ms=0, duration_ms=5000),
        VisualClip(asset_id="v0", start_ms=0, duration_ms=3000),
        VisualClip(asset_id="v1", start_ms=3000, duration_ms=2600),
        Caption(text="hello", start_ms=0, duration_ms=1000),
    ]
    return Timeline(duration_ms=5600, assets=assets, items=items)


def src(i: int, kind: str = "pubmed") -> Source:
    return Source(
        id=f"PMID:{i}",
        kind=kind,
        subject="x",
        title=f"T{i}",
        year=2020,
        url=f"https://u/{i}",
        evidence_level="animal",
        level_basis="mesh",
        excerpt="e",
    )


def test_cards_extend_timeline_and_cover_visuals():
    tl = add_research_cards(timeline(), [src(1), src(2)])
    assert tl.duration_ms == 5600 + SOURCES_CARD_MS
    assert tl.visuals()[-1].start_ms + tl.visuals()[-1].duration_ms == tl.duration_ms
    disclaimer, sources = tl.cards()
    assert disclaimer.role == "disclaimer" and disclaimer.heading == DISCLAIMER and disclaimer.start_ms == 0
    assert sources.start_ms == 5600 and sources.lines == ["PubMed 1 (2020)", "PubMed 2 (2020)"]
    assert Timeline.model_validate_json(tl.model_dump_json()) == tl  # round-trips through timeline.json
    assert sources.srt_text() == f"{DISCLAIMER} Sources: PubMed 1 (2020), PubMed 2 (2020)."


def test_card_lists_studies_before_fda_numbers():
    fda = src(9, "fda_approval").model_copy(update={"id": "FDA:NDA1"})
    assert add_research_cards(timeline(), [fda, src(1)]).cards()[1].lines == ["PubMed 1 (2020)", "FDA NDA1 (2020)"]


def test_card_list_is_capped():
    tl = add_research_cards(timeline(), [src(i) for i in range(12)])
    lines = tl.cards()[1].lines
    assert len(lines) == MAX_CARD_SOURCES + 1 and lines[-1] == "+4 more in the description"


def test_labels_per_source_kind():
    assert source_label(src(5)) == "PubMed 5 (2020)"
    trial = src(1, "trial").model_copy(update={"id": "NCT01234567", "year": None})
    assert source_label(trial) == "ClinicalTrials.gov NCT01234567"
    fda = src(1, "fda_approval").model_copy(update={"id": "FDA:NDA215256", "year": 2021})
    assert source_label(fda) == "FDA NDA215256 (2021)"


def test_cited_sources_and_description():
    fs = sheet()
    used = cited_sources(fs, [[], ["R1"], ["C1", "C2"]])
    assert [s.id for s in used] == ["FDA-SEARCH:BPC-157", "PMID:1"]
    text = description("Title", fs, used)
    assert text.startswith("Title\n\n" + DISCLAIMER)
    assert "BPC-157 is not FDA-approved" in text and "https://pubmed.ncbi.nlm.nih.gov/1/" in text


def test_card_validation_limits():
    with pytest.raises(ValueError):
        Card(role="sources", heading="x", lines=["a"] * 13, start_ms=0, duration_ms=1)
    with pytest.raises(ValueError):
        Timeline(
            duration_ms=1000, assets=[], items=[Card(role="disclaimer", heading="d", start_ms=500, duration_ms=600)]
        )


def test_card_pngs(tmp_path):
    tl = add_research_cards(timeline(), [src(1), src(2)])
    banner = render_card_png(tl.cards()[0], 1080, 1920, tmp_path / "d.png")
    full = render_card_png(tl.cards()[1], 1080, 1920, tmp_path / "s.png")
    assert banner.y < 1920 * 0.15  # top of the frame, away from template captions
    with Image.open(full.path) as img:
        assert img.size == (1080, 1920) and (full.x, full.y) == (0, 0)
        assert img.getpixel((5, 5))[3] > 200  # opaque panel so the list is readable over any footage
