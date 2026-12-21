"""Tests for VS-15-004: Researched script mode — cited claims for any non-medical topic.

All tests run 100% offline on recorded HTTP/LLM replies (no live model or network calls).
"""

from __future__ import annotations

import json
import subprocess

import httpx
import pytest

from tests.research_fixtures import researcher
from video_studio.config import get_settings
from video_studio.intel.format_profile import FormatProfile, SectionBeat, VisualRecipe
from video_studio.pipeline import Providers, run_pipeline
from video_studio.providers.offline import DeterministicScriptProvider, EspeakTTS, ProceduralMediaProvider
from video_studio.research import (
    FactSheet,
    GuardrailBlocked,
    OutlineChapter,
    ReferenceOutline,
    ResearchConfig,
    Researcher,
    evaluate_structure_rubric,
)
from video_studio.research.factsheet import Claim, Subject
from video_studio.research.general import SourceDocument, compute_content_sha256
from video_studio.research.http import CachedHttp
from video_studio.research.llm import Budget, OpenRouterChat
from video_studio.research.script import GroundedScript, GroundedSentence, guarded_script
from video_studio.research.sources import (
    Source,
    parse_crossref,
    parse_efetch,
    parse_openalex,
    reconstruct_openalex_abstract,
    source_from_general_doc,
)

TOPIC = "Why loss aversion and the Zeigarnik effect shape everyday choices"
MODELS = {"research": "m", "script": "m", "verify": "m"}


def _reference_outline() -> ReferenceOutline:
    return ReferenceOutline(
        title="Behavioral Psychology Explainer",
        hook_pattern="Open with a relatable everyday paradox as a question.",
        tone_voice_notes="Curious, crisp, evidence-grounded.",
        chapters=[
            OutlineChapter(
                id="ch1",
                title="The Everyday Paradox",
                role="hook",
                purpose="Ask why small losses and unfinished tasks linger mentally.",
                expects_named_effect_or_study=False,
            ),
            OutlineChapter(
                id="ch2",
                title="Why Losses Hurt More",
                role="study",
                purpose="Introduce loss aversion and endowment research.",
                expects_named_effect_or_study=True,
            ),
            OutlineChapter(
                id="ch3",
                title="The Open-Loop Memory Pull",
                role="study",
                purpose="Introduce the classic interrupted-task memory effect.",
                expects_named_effect_or_study=True,
            ),
            OutlineChapter(
                id="ch4",
                title="Closing the Loop",
                role="payoff",
                purpose="Cite experimental evidence on how concrete planning quiets unfulfilled goals.",
                expects_named_effect_or_study=True,
            ),
        ],
    )


def _general_sheet() -> FactSheet:
    s1 = Source(
        id="OPENALEX:W197900001",
        kind="openalex",
        subject="loss aversion",
        title="Prospect Theory: An Analysis of Decision under Risk",
        year=1979,
        url="https://doi.org/10.2307/1914185",
        evidence_level="empirical_study",
        level_basis="title_abstract",
        excerpt="Kahneman and Tversky found losses feel roughly 2 times stronger than equal gains.",
        authors=["Daniel Kahneman", "Amos Tversky"],
        study="Prospect Theory",
        journal="Econometrica",
        doi="10.2307/1914185",
    )
    s2 = Source(
        id="OPENALEX:W192700003",
        kind="openalex",
        subject="Zeigarnik effect",
        title="On Finished and Unfinished Tasks",
        year=1927,
        url="https://doi.org/10.1007/BF02411556",
        evidence_level="empirical_study",
        level_basis="title_abstract",
        excerpt="Participants recalled interrupted tasks nearly 90 percent better than completed tasks.",
        authors=["Bluma Zeigarnik"],
        study="Zeigarnik Effect Experiment",
        journal="Psychologische Forschung",
    )
    s3 = Source(
        id="DOI:10.1037/a0022274",
        kind="crossref",
        subject="Zeigarnik effect",
        title="Consider It Done! Plan Making Can Eliminate the Cognitive Effects of Unfulfilled Goals",
        year=2011,
        url="https://doi.org/10.1037/a0022274",
        evidence_level="peer_reviewed",
        level_basis="work_type",
        excerpt="Writing down a concrete plan eliminated intrusive cognitive interference from unfulfilled goals.",
        authors=["E. J. Masicampo", "Roy F. Baumeister"],
        study="Consider It Done!",
        journal="Journal of Personality and Social Psychology",
        doi="10.1037/a0022274",
    )
    return FactSheet(
        domain="general",
        topic=TOPIC,
        generated_at="2026-12-13T00:00:00+00:00",
        models=MODELS,
        subjects=[
            Subject(name="loss aversion", kind="phenomenon"),
            Subject(name="Zeigarnik effect", kind="phenomenon"),
        ],
        focus_terms=["decision making"],
        regulatory=[],
        claims=[
            Claim(
                id="C1",
                text="In choice experiments, losses feel roughly 2 times stronger than equal gains.",
                sources=[s1.id],
                evidence_level="empirical_study",
                kind="finding",
                study="Prospect Theory",
                author="Kahneman & Tversky",
                year=1979,
                effect="loss aversion",
            ),
            Claim(
                id="C2",
                text="Participants recalled interrupted tasks nearly 90 percent better than completed tasks.",
                sources=[s2.id],
                evidence_level="empirical_study",
                kind="finding",
                study="On Finished and Unfinished Tasks",
                author="Zeigarnik",
                year=1927,
                effect="Zeigarnik effect",
            ),
            Claim(
                id="C3",
                text="Writing down a concrete plan eliminated intrusive cognitive interference from unfulfilled goals.",
                sources=[s3.id],
                evidence_level="peer_reviewed",
                kind="finding",
                study="Consider It Done!",
                author="Masicampo & Baumeister",
                year=2011,
                effect="plan-making relief",
            ),
        ],
        sources={s1.id: s1, s2.id: s2, s3.id: s3},
    )


def _chat_queue(responses: dict[str, list[dict]]) -> tuple[OpenRouterChat, list[str]]:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sys_msg = body["messages"][0]["content"]
        if "structure rubric evaluator" in sys_msg[:80]:
            role = "rubric"
        elif "fact-checker" in sys_msg[:80]:
            role = "verify"
        elif "research analyst" in sys_msg[:80]:
            role = "synthesis"
        elif "You identify" in sys_msg[:80]:
            role = "entities"
        else:
            role = "write"
        calls.append(role)
        content = json.dumps(responses[role].pop(0))
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}], "usage": {"cost": 0.0005}})

    return OpenRouterChat("test-key", client=httpx.Client(transport=httpx.MockTransport(handler))), calls


def test_scholarly_source_parsers_extract_authors_year_study_and_general_doc_bridge():
    assert reconstruct_openalex_abstract({"Loss": [0], "aversion": [1], "persists.": [2]}) == "Loss aversion persists."

    oa = parse_openalex(
        json.dumps(
            {
                "results": [
                    {
                        "id": "https://openalex.org/W42",
                        "display_name": "Prospect Theory",
                        "publication_year": 1979,
                        "type": "article",
                        "doi": "https://doi.org/10.2307/1914185",
                        "authorships": [
                            {"author": {"display_name": "Daniel Kahneman"}},
                            {"author": {"display_name": "Amos Tversky"}},
                        ],
                        "primary_location": {"source": {"display_name": "Econometrica"}},
                        "abstract_inverted_index": {"Experiment": [0], "showed": [1], "losses": [2], "loom": [3]},
                    }
                ]
            }
        ),
        "loss aversion",
    )
    assert len(oa) == 1
    assert oa[0].short_author() == "Kahneman & Tversky"
    assert oa[0].year == 1979 and oa[0].doi == "10.2307/1914185" and oa[0].evidence_level == "empirical_study"

    cr = parse_crossref(
        json.dumps(
            {
                "message": {
                    "items": [
                        {
                            "DOI": "10.1037/a0022274",
                            "title": ["Consider It Done!"],
                            "type": "journal-article",
                            "published-print": {"date-parts": [[2011]]},
                            "author": [
                                {"given": "E. J.", "family": "Masicampo"},
                                {"given": "Roy F.", "family": "Baumeister"},
                            ],
                            "container-title": ["JPSP"],
                            "abstract": "<p>Unfulfilled goals intrude until planned.</p>",
                        }
                    ]
                }
            }
        ),
        "Zeigarnik effect",
    )
    assert len(cr) == 1 and cr[0].short_author() == "Masicampo & Baumeister" and cr[0].year == 2011

    xml = """<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>999</PMID><Article>
    <Journal><Title>Cognition</Title><JournalIssue><PubDate><Year>2020</Year></PubDate></JournalIssue></Journal>
    <ArticleTitle>Memory study</ArticleTitle>
    <AuthorList><Author><LastName>Roediger</LastName><ForeName>Henry</ForeName></Author></AuthorList>
    <Abstract><AbstractText>Participants recalled items better after testing.</AbstractText></Abstract>
    </Article></MedlineCitation></PubmedArticle></PubmedArticleSet>"""
    pm = parse_efetch(xml, "testing effect")
    assert pm[0].short_author() == "Roediger" and pm[0].journal == "Cognition" and pm[0].year == 2020

    body = "A peer-reviewed summary of cognitive biases published in 2022."
    doc = SourceDocument(
        source_id="web-psych-1",
        url="https://apa.org/biases",
        title="Cognitive Biases Overview",
        body=body,
        content_sha256=compute_content_sha256(body),
        fetched_at="2026-12-13T00:00:00Z",
        published_at="2022-05-01",
        kind="web_page",
    )
    bridged = source_from_general_doc(doc, "cognitive bias", authors=["Jane Doe"])
    assert bridged.id == "web-psych-1" and bridged.year == 2022 and bridged.content_sha256 == doc.content_sha256


def test_format_profile_converts_to_reference_outline_marking_study_chapters():
    fp = FormatProfile(
        hook_pattern="Ask a surprising everyday psychology question",
        section_beats=(
            SectionBeat(beat="Relatable hook question", runtime_pct=15.0),
            SectionBeat(beat="Classic psychology study explaining the bias", runtime_pct=40.0),
            SectionBeat(beat="Named effect in memory experiment", runtime_pct=30.0),
            SectionBeat(beat="Practical takeaway close", runtime_pct=15.0),
        ),
        retention_devices=("open loop", "contrast"),
        tone_voice_notes="Clear, grounded, conversational",
        cta=None,
        wpm_target=165.0,
        visual_recipe=VisualRecipe(
            palette_hexes=("#0d1017", "#f8f9fa"),
            character_description=None,
            scene_types=("whiteboard",),
            on_screen_text_density="low",
        ),
    )
    outline = ReferenceOutline.from_format_profile(fp, title="Psychology Explainer")
    assert [c.id for c in outline.chapters] == ["ch1", "ch2", "ch3", "ch4"]
    assert [c.expects_named_effect_or_study for c in outline.chapters] == [False, True, True, False]
    assert outline.hook_pattern == fp.hook_pattern


def test_recorded_psychology_replay_builds_cited_fact_sheet_script_and_rubric(tmp_path):
    r, replay = researcher("psych_loss_aversion", tmp_path / "cache", mode="on")
    r = Researcher(
        ResearchConfig(
            mode="on",
            models=r.config.models,
            max_usd=0.5,
            max_seconds=300,
            min_coverage=0.7,
            domain="general",
        ),
        r.chat,
        r.http,
    )
    budget = r.budget()
    decision = r.decide(TOPIC, budget)
    assert decision.active and decision.entities is not None and not decision.entities.is_medical

    sheet = r.fact_sheet(TOPIC, decision.entities, budget)
    assert sheet.domain == "general" and sheet.regulatory == []
    assert len(sheet.claims) == 4
    # Fabricated-author claim in recorded synthesis reply was deterministically dropped.
    assert len(sheet.dropped_claims) == 1 and "Dr. Nobody" in sheet.dropped_claims[0]["reason"]
    for claim in sheet.claims:
        assert claim.study and claim.author and claim.year

    result = r.script(TOPIC, sheet, budget, outline=_reference_outline())
    assert not replay.unmatched, replay.unmatched
    assert result.report["passed"] is True
    assert result.report["domain"] == "general"
    assert result.report["rubric"]["passed"] is True
    assert result.report["rubric"]["overall_score"] >= 9.0
    assert {c["author"] for c in result.report["citations"]} == {
        "Kahneman & Tversky",
        "Kahneman et al.",
        "Zeigarnik",
        "Masicampo & Baumeister",
    }
    assert {c["year"] for c in result.report["citations"]} == {1979, 1990, 1927, 2011}


def test_unsupported_claim_triggers_one_rewrite_and_fails_with_user_facing_reason_if_still_present():
    sheet = _general_sheet()
    bad_draft = {
        "title": "Loss Aversion and Unfinished Tasks",
        "sentences": [
            {"chapter": "ch1", "text": "Why do losses linger?", "claims": []},
            {
                "chapter": "ch2",
                "text": (
                    "In 1979, Kahneman & Tversky found loss aversion makes losses feel 2 times stronger than gains."
                ),
                "claims": ["C1"],
            },
            {
                "chapter": "ch3",
                "text": (
                    "In 1927, Zeigarnik discovered the Zeigarnik effect with 90 percent better recall "
                    "of interrupted tasks."
                ),
                "claims": ["C2"],
            },
            {
                "chapter": "ch4",
                "text": "Brain scans also proved humans forget 80 percent of goals in 5 minutes.",
                "claims": ["C3"],
            },
        ],
        "search_terms": ["notebook desk"],
    }
    # Even if 3 of 4 sentences are supported (75% >= 70%), strict mode MUST NOT let an unsupported claim ship.
    verdict_unsupported = {
        "sentences": [
            {"index": 0, "verdict": "framing", "rewrite": None, "reason": "question"},
            {"index": 1, "verdict": "supported", "rewrite": None, "reason": "ok"},
            {"index": 2, "verdict": "supported", "rewrite": None, "reason": "ok"},
            {"index": 3, "verdict": "unsupported", "rewrite": None, "reason": "not in Masicampo & Baumeister 2011"},
        ]
    }
    chat, calls = _chat_queue(
        {
            "write": [bad_draft, bad_draft],
            "verify": [verdict_unsupported, verdict_unsupported],
        }
    )
    with pytest.raises(GuardrailBlocked) as exc:
        guarded_script(TOPIC, sheet, chat, MODELS, Budget(1.0, 60), min_coverage=0.7)

    assert calls == ["write", "verify", "write", "verify"]
    assert exc.value.retryable is False
    msg = str(exc.value)
    assert msg.startswith("Research guardrails blocked this video")
    assert "unsupported_claim" in msg and "after one rewrite" in msg
    assert exc.value.report["passed"] is False and len(exc.value.report["attempts"]) == 2


def test_one_rewrite_repairs_unsupported_claim_and_missing_study_in_chapter():
    sheet = _general_sheet()
    outline = _reference_outline()
    first_bad = {
        "title": "Loss Aversion and Unfinished Tasks",
        "sentences": [
            {"chapter": "ch1", "text": "Why do losses linger?", "claims": []},
            {"chapter": "ch2", "text": "People dislike losing money in general.", "claims": ["C1"]},
            {"chapter": "ch3", "text": "Unfinished tasks stay in mind.", "claims": ["C2"]},
            {"chapter": "ch4", "text": "Writing a list helps everyone double their IQ.", "claims": ["C3"]},
        ],
        "search_terms": ["notebook"],
    }
    second_good = {
        "title": "Loss Aversion and Unfinished Tasks",
        "sentences": [
            {"chapter": "ch1", "text": "Why do losses linger?", "claims": []},
            {
                "chapter": "ch2",
                "text": (
                    "In 1979, Kahneman & Tversky showed loss aversion in Prospect Theory makes losses feel "
                    "2 times stronger than gains."
                ),
                "claims": ["C1"],
            },
            {
                "chapter": "ch3",
                "text": (
                    "In 1927, Zeigarnik documented the Zeigarnik effect with nearly 90 percent better recall "
                    "for interrupted tasks."
                ),
                "claims": ["C2"],
            },
            {
                "chapter": "ch4",
                "text": (
                    "In 2011, Masicampo & Baumeister showed in Consider It Done! that writing a concrete plan "
                    "eliminated cognitive interference."
                ),
                "claims": ["C3"],
            },
        ],
        "search_terms": ["notebook"],
    }
    v_first = {
        "sentences": [
            {"index": 0, "verdict": "framing", "rewrite": None, "reason": "ok"},
            {"index": 1, "verdict": "supported", "rewrite": None, "reason": "ok"},
            {"index": 2, "verdict": "supported", "rewrite": None, "reason": "ok"},
            {"index": 3, "verdict": "unsupported", "rewrite": None, "reason": "IQ claim not in fact sheet"},
        ]
    }
    v_second = {
        "sentences": [
            {"index": 0, "verdict": "framing", "rewrite": None, "reason": "ok"},
            {"index": 1, "verdict": "supported", "rewrite": None, "reason": "ok"},
            {"index": 2, "verdict": "supported", "rewrite": None, "reason": "ok"},
            {"index": 3, "verdict": "supported", "rewrite": None, "reason": "ok"},
        ]
    }
    chat, calls = _chat_queue({"write": [first_bad, second_good], "verify": [v_first, v_second]})
    result = guarded_script(
        TOPIC,
        sheet,
        chat,
        MODELS,
        Budget(1.0, 60),
        min_coverage=0.7,
        outline=outline,
        run_rubric_judge=False,
    )
    assert calls == ["write", "verify", "write", "verify"]
    assert result.report["passed"] is True
    assert len(result.report["attempts"]) == 2
    assert result.report["rubric"]["passed"] is True


def test_structure_rubric_checks_named_study_placement_not_word_count():
    sheet = _general_sheet()
    outline = _reference_outline()

    # Concise script that puts the named effect/study + author + year in every required chapter -> PASSES rubric!
    concise_script = GroundedScript(
        title="Mind Traps",
        sentences=[
            GroundedSentence(chapter="ch1", text="Why do small losses linger?", claims=[]),
            GroundedSentence(
                chapter="ch2",
                text="Kahneman & Tversky (1979) proved loss aversion in Prospect Theory: losses feel 2 times stronger.",
                claims=["C1"],
            ),
            GroundedSentence(
                chapter="ch3",
                text="Zeigarnik (1927) named the Zeigarnik effect: 90 percent better recall of unfinished tasks.",
                claims=["C2"],
            ),
            GroundedSentence(
                chapter="ch4",
                text=(
                    "Masicampo & Baumeister (2011) in Consider It Done! showed a concrete plan stops the interference."
                ),
                claims=["C3"],
            ),
        ],
    )
    ok = evaluate_structure_rubric(TOPIC, concise_script, outline, sheet)
    assert ok.passed is True and ok.overall_score >= 9.0

    # Much longer, wordy script that omits the named study in ch3 (required by outline) -> FAILS rubric!
    wordy_missing_study = GroundedScript(
        title="Mind Traps",
        sentences=[
            GroundedSentence(
                chapter="ch1",
                text="Have you ever wondered why an ordinary setback keeps replaying inside your head all afternoon?",
                claims=[],
            ),
            GroundedSentence(
                chapter="ch2",
                text=(
                    "Kahneman & Tversky (1979) demonstrated loss aversion in Prospect Theory with losses feeling "
                    "2 times stronger."
                ),
                claims=["C1"],
            ),
            GroundedSentence(
                chapter="ch3",
                text=(
                    "Whenever people pause in the middle of a busy afternoon routine, their brains keep spinning "
                    "on loose threads and nagging errands even after they sit down to relax at dinner."
                ),
                claims=[],
            ),
            GroundedSentence(
                chapter="ch4",
                text=(
                    "Masicampo & Baumeister (2011) in Consider It Done! showed writing a concrete plan "
                    "stops interference."
                ),
                claims=["C3"],
            ),
        ],
    )
    bad = evaluate_structure_rubric(TOPIC, wordy_missing_study, outline, sheet)
    assert bad.passed is False
    assert any("ch3" in p and "named effect or study" in p for p in bad.problems)


@pytest.mark.render
def test_researched_general_pipeline_renders_verified_mp4_with_citations_and_no_medical_disclaimer(tmp_path):
    r, replay = researcher("psych_loss_aversion", tmp_path / "cache", mode="on")
    r = Researcher(
        ResearchConfig(
            mode="on",
            models=r.config.models,
            max_usd=0.5,
            max_seconds=300,
            min_coverage=0.7,
            domain="general",
        ),
        r.chat,
        r.http,
    )
    job = tmp_path / "job"
    provs = Providers(DeterministicScriptProvider(), ProceduralMediaProvider(), EspeakTTS(), research=r)
    summary = run_pipeline(
        TOPIC,
        job,
        provs,
        get_settings(),
        research_outline=_reference_outline().model_dump(mode="json"),
        research_domain="general",
    )
    assert not replay.unmatched, replay.unmatched

    research = json.loads((job / "research.json").read_text())
    assert research["domain"] == "general" and research["regulatory"] == []
    verification = json.loads((job / "verification.json").read_text())
    assert verification["passed"] is True and verification["rubric"]["passed"] is True
    script = json.loads((job / "script.json").read_text())
    assert script["research"] is True and script["domain"] == "general"
    assert len(script["chapters"]) == len(script["sentences"])
    assert len(script["citations"]) == 4

    tl = json.loads((job / "timeline.json").read_text())
    cards = [i for i in tl["items"] if i["type"] == "card"]
    # General science/psychology videos get a Sources card and NO fake medical disclaimer banner.
    assert [c["role"] for c in cards] == ["sources"]
    assert any("Kahneman" in line for line in cards[0]["lines"])
    desc = (job / "description.txt").read_text()
    assert "Not medical advice" not in desc
    assert "Kahneman" in desc and "1979" in desc and "Zeigarnik" in desc and "1927" in desc

    probe = json.loads(
        subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-print_format",
                "json",
                "-show_streams",
                "-show_format",
                str(job / "output.mp4"),
            ],
            capture_output=True,
            check=True,
        ).stdout
    )
    v = next(s for s in probe["streams"] if s["codec_type"] == "video")
    assert (v["width"], v["height"]) == (1080, 1920)
    assert any(s["codec_type"] == "audio" for s in probe["streams"])
    assert float(probe["format"]["duration"]) > 1.0
    assert summary["research"]["claims"] == 4


def test_blocked_general_script_fails_before_media_stage(tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    (job / "research.json").write_text(_general_sheet().model_dump_json())
    bad = {
        "title": "Loss Aversion",
        "sentences": [
            {"chapter": "ch1", "text": "Why do losses linger?", "claims": []},
            {"chapter": "ch2", "text": "Unverified brain myth about 95 percent memory loss.", "claims": ["C1"]},
            {"chapter": "ch3", "text": "Zeigarnik (1927) studied interrupted tasks.", "claims": ["C2"]},
        ],
        "search_terms": ["notebook"],
    }
    v = {
        "sentences": [
            {"index": 0, "verdict": "framing", "rewrite": None, "reason": "ok"},
            {"index": 1, "verdict": "unsupported", "rewrite": None, "reason": "invented brain myth"},
            {"index": 2, "verdict": "supported", "rewrite": None, "reason": "ok"},
        ]
    }
    chat, _ = _chat_queue({"write": [bad, bad], "verify": [v, v]})
    r = Researcher(
        ResearchConfig("on", MODELS, 0.5, 300, 0.7, domain="general"),
        chat,
        CachedHttp(None, client=httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(599)))),
    )
    provs = Providers(DeterministicScriptProvider(), ProceduralMediaProvider(), EspeakTTS(), research=r)
    with pytest.raises(GuardrailBlocked):
        run_pipeline(TOPIC, job, provs, get_settings(), research_domain="general")
    assert (job / "verification.json").exists()
    assert not (job / "script.json").exists() and not (job / "media.json").exists()
