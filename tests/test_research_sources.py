"""Evidence parsing from recorded PubMed / ClinicalTrials.gov / openFDA responses."""

import json

import httpx
import pytest

from tests.research_fixtures import FIXTURES, Replay
from video_studio.providers.base import ProviderError
from video_studio.research.http import CachedHttp
from video_studio.research.sources import (
    _brand,
    _matches,
    classify_pubmed,
    clinical_trials,
    fda_status,
    parse_efetch,
    pubmed_fetch,
    pubmed_queries,
    pubmed_search,
)


def _names(fixture: str, index: int = 0) -> tuple[str, list[str], list[str]]:
    """Subject, names and focus terms exactly as the recorded entity agent returned them."""
    first = json.loads(sorted((FIXTURES / fixture).glob("001_*.json"))[0].read_text())
    entities = json.loads(json.loads(first["body"])["choices"][0]["message"]["content"])
    subject = entities["subjects"][index]
    return subject["name"], [subject["name"], *subject["synonyms"]], entities["focus_terms"]


def _recorded(name: str, url_part: str) -> list[dict]:
    out = []
    for f in sorted((FIXTURES / name).glob("*.json")):
        e = json.loads(f.read_text())
        if url_part in e["url"]:
            out.append(e)
    return out


@pytest.mark.parametrize(
    ("pub_types", "mesh", "text", "level"),
    [
        (["Journal Article", "Randomized Controlled Trial"], ["Humans"], "", "human_rct"),
        (["Review"], ["Animals", "Humans"], "", "review"),
        (["Clinical Trial, Phase II"], [], "", "human_trial"),
        (["Journal Article"], ["Animals", "Rats", "Tendon Injuries"], "", "animal"),
        (["Journal Article"], ["Humans", "Fibroblasts", "Cells, Cultured"], "", "in_vitro"),
        (["Journal Article"], ["Humans", "Cohort Studies"], "", "human_observational"),
        (["Journal Article"], [], "BPC 157 improved healing of the Achilles tendon in rats.", "animal"),
        (["Journal Article"], [], "Cultured fibroblasts were exposed in vitro.", "in_vitro"),
        (["Journal Article"], [], "Patients were randomized to drug or placebo.", "human_rct"),
        (["Journal Article"], [], "A peptide.", "unknown"),
    ],
)
def test_classify_pubmed(pub_types, mesh, text, level):
    assert classify_pubmed(pub_types, mesh, text)[0] == level


def test_parse_recorded_efetch():
    efetch = _recorded("bpc157", "efetch.fcgi")[0]
    sources = parse_efetch(efetch["body"], "BPC-157")
    assert len(sources) == len(efetch["params"]["id"].split(","))
    first = sources[0]
    assert first.id.startswith("PMID:") and first.url == f"https://pubmed.ncbi.nlm.nih.gov/{first.id[5:]}/"
    assert all(s.title and s.excerpt and s.year and s.year > 1990 for s in sources)
    review = next(s for s in sources if s.id == "PMID:40005999")
    assert review.evidence_level == "review" and "gastric juice" in review.excerpt


def test_parse_efetch_rejects_garbage():
    with pytest.raises(ProviderError) as exc:
        parse_efetch("<not xml", "x")
    assert exc.value.retryable


def test_pubmed_search_and_fetch_via_replay(tmp_path):
    replay = Replay("bpc157")
    http = CachedHttp(tmp_path, client=replay.client(), sleep=lambda _s: None)
    subject, names, focus = _names("bpc157")
    term, retmax = pubmed_queries(names, focus)[0]
    ids = pubmed_search(http, term, retmax)
    assert ids and all(i.isdigit() for i in ids)
    efetch = _recorded("bpc157", "efetch.fcgi")[0]
    fetched = pubmed_fetch(http, efetch["params"]["id"].split(","), subject)
    assert [s.id for s in fetched] == [f"PMID:{i}" for i in efetch["params"]["id"].split(",")]
    assert not replay.unmatched


def test_clinical_trials_are_registrations(tmp_path):
    replay = Replay("bpc157")
    http = CachedHttp(tmp_path, client=replay.client(), sleep=lambda _s: None)
    subject, names, _ = _names("bpc157")
    trials = clinical_trials(http, names, subject)
    assert trials and not replay.unmatched
    assert all(t.id.startswith("NCT") and t.evidence_level == "trial_registration" for t in trials)
    assert all("Results posted:" in t.excerpt for t in trials)


def test_fda_not_approved_from_404(tmp_path):
    replay = Replay("bpc157")
    http = CachedHttp(tmp_path, client=replay.client(), sleep=lambda _s: None)
    subject, names, _ = _names("bpc157")
    finding = fda_status(http, names, subject)
    assert not finding.approved and finding.brands == []
    assert [s.kind for s in finding.sources] == ["fda_search"]


def test_fda_approved_with_brands_and_labels(tmp_path):
    replay = Replay("sema")
    http = CachedHttp(tmp_path, client=replay.client(), sleep=lambda _s: None)
    subject, names, _ = _names("sema")
    finding = fda_status(http, names, subject)
    assert not replay.unmatched, replay.unmatched
    assert finding.approved and finding.brands == ["Ozempic", "Rybelsus", "Wegovy"]
    labels = [s for s in finding.sources if s.kind == "fda_label"]
    assert labels and all("indications and usage" in s.excerpt for s in labels)
    assert len({s.title for s in labels}) == len(labels)  # repackager duplicates dropped


def test_matching_and_brand_names():
    record = {"products": [{"brand_name": "WEGOVY HD", "active_ingredients": [{"name": "SEMAGLUTIDE"}]}]}
    assert _matches(record, ["semaglutide"]) and not _matches(record, ["glutide"])
    assert _brand("MOUNJARO KWIKPEN") == "Mounjaro" and _brand("ZEPBOUND (AUTOINJECTOR)") == "Zepbound"


def test_names_are_ascii_for_openfda():
    from video_studio.research.sources import _DRUGSFDA_FIELDS, _fda_search, clean_name

    assert clean_name("Thymosin β4") == "Thymosin beta4"
    assert clean_name("α-MSH") == "alpha-MSH"
    assert _fda_search(["Thymosin β4"], _DRUGSFDA_FIELDS).isascii()


def test_pubmed_query_shapes():
    queries = pubmed_queries(['BPC-157"; DROP', "PL 14736"], ["tendon healing"])
    assert queries[0][0].startswith('("BPC-157 DROP" OR "PL 14736") AND ("tendon healing")')
    assert (
        pubmed_queries(["GIP/GLP-1"], [])[0][0] == '("GIP GLP-1") AND (randomized controlled trial[pt] OR '
        "clinical trial[pt] OR meta-analysis[pt])"
    )
    assert any("randomized controlled trial[pt]" in q for q, _ in queries)
    assert any("WADA" in q for q, _ in queries)


def test_pubmed_fetch_empty_makes_no_request():
    def boom(_request):
        raise AssertionError("no request expected")

    http = CachedHttp(None, client=httpx.Client(transport=httpx.MockTransport(boom)))
    assert pubmed_fetch(http, [], "x") == []


def test_chemical_names_are_not_used_as_search_terms():
    from video_studio.research.sources import searchable

    iupac = "N-(1-oxohexadecyl)-L-alanyl-L-alpha-glutamyl-L-tyrosyl-L-leucyl-L-alpha-aspartyl-L-lysyl"
    assert searchable(["semaglutide", "Ozempic", iupac, "Ozempic", "glucagon-like peptide 1 receptor agonist"]) == [
        "semaglutide",
        "Ozempic",
    ]


def test_trial_phases_are_written_as_words():
    from video_studio.research.sources import _phase_name

    assert [_phase_name(p) for p in ("PHASE1", "EARLY_PHASE1", "PHASE3", "NA")] == [
        "Phase 1",
        "Early Phase 1",
        "Phase 3",
        "not applicable",
    ]
