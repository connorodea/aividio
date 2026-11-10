"""Research stage inside the real pipeline, replaying recorded PubMed/ClinicalTrials.gov/openFDA/OpenRouter traffic."""

import json
import subprocess
import uuid

import httpx
import pytest

from tests.research_fixtures import researcher
from tests.test_research_guard import BAD, chat_with, sheet, verdicts
from video_studio.config import get_settings
from video_studio.pipeline import Providers, _research, run_pipeline
from video_studio.providers.offline import DeterministicScriptProvider, EspeakTTS, ProceduralMediaProvider
from video_studio.research import ResearchConfig, Researcher
from video_studio.research.cards import DISCLAIMER, SOURCES_CARD_MS
from video_studio.research.http import CachedHttp
from video_studio.research.script import GuardrailBlocked

TOPIC = "BPC-157 benefits for healing injuries"


def providers(r) -> Providers:
    return Providers(DeterministicScriptProvider(), ProceduralMediaProvider(), EspeakTTS(), research=r)


def offline_researcher(chat=None) -> Researcher:
    def refuse(request):
        raise AssertionError(f"unexpected network call: {request.url}")

    client = httpx.Client(transport=httpx.MockTransport(refuse))
    from video_studio.research.llm import OpenRouterChat

    config = ResearchConfig("on", {"research": "m", "script": "m", "verify": "m"}, 0.5, 300, 0.7)
    return Researcher(config, chat or OpenRouterChat("k", client=client), CachedHttp(None, client=client))


@pytest.mark.render
def test_researched_video_end_to_end(tmp_path):
    r, replay = researcher("bpc157", tmp_path / "cache")
    job = tmp_path / "job"
    summary = run_pipeline(TOPIC, job, providers(r), get_settings())
    assert not replay.unmatched, replay.unmatched

    research = json.loads((job / "research.json").read_text())
    assert research["regulatory"][0]["fda_status"] == "not_approved"
    claims = {c["id"]: c for c in research["claims"]}
    assert claims["R1"]["text"].startswith("BPC-157 is not an FDA-approved drug")
    assert all(c["sources"] and set(c["sources"]) <= set(research["sources"]) for c in claims.values())
    assert research["dropped_claims"] and "cured" in research["dropped_claims"][0]["reason"]

    verification = json.loads((job / "verification.json").read_text())
    assert verification["passed"] and verification["attempts"][0]["violations"] == []
    assert {u["step"] for u in verification["usage"]} >= {"entities", "synthesis", "script", "verify"}

    script = json.loads((job / "script.json").read_text())
    assert script["research"] and len(script["claims"]) == len(script["sentences"])
    assert any("R1" in ids for ids in script["claims"])

    tl = json.loads((job / "timeline.json").read_text())
    cards = [i for i in tl["items"] if i["type"] == "card"]
    assert [c["role"] for c in cards] == ["disclaimer", "sources"]
    assert cards[1]["start_ms"] + SOURCES_CARD_MS == tl["duration_ms"] and cards[1]["footer"] == DISCLAIMER
    assert any(line.startswith("PubMed") for line in cards[1]["lines"])

    srt = (job / "captions.srt").read_text()
    assert "Sources: PubMed" in srt.split("\n\n")[-1] and DISCLAIMER in srt
    description = (job / "description.txt").read_text()
    assert "not FDA-approved" in description and "https://pubmed.ncbi.nlm.nih.gov/" in description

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
    assert (v["width"], v["height"]) == (1080, 1920) and any(s["codec_type"] == "audio" for s in probe["streams"])
    assert summary["research"]["claims"] == len(claims) and summary["research"]["cost_usd"] > 0

    # Resume: with the fact sheet and script on disk, a re-render makes no research calls at all.
    for name in ("timeline.json", "output.mp4", "description.txt"):
        (job / name).unlink()
    run_pipeline(TOPIC, job, providers(offline_researcher()), get_settings())
    tl2 = json.loads((job / "timeline.json").read_text())
    assert [i["role"] for i in tl2["items"] if i["type"] == "card"] == ["disclaimer", "sources"]


def test_approved_drugs_fact_sheet_and_script(tmp_path):
    r, replay = researcher("sema", tmp_path / "cache")
    budget = r.budget()
    decision = r.decide("Semaglutide vs tirzepatide for weight loss", budget)
    sheet_ = r.fact_sheet("Semaglutide vs tirzepatide for weight loss", decision.entities, budget)
    regs = {x.subject.lower(): x for x in sheet_.regulatory}
    assert regs["semaglutide"].fda_status == "approved" and regs["semaglutide"].brands == [
        "Ozempic",
        "Rybelsus",
        "Wegovy",
    ]
    assert regs["tirzepatide"].brands == ["Mounjaro", "Zepbound"]
    levels = {c.evidence_level for c in sheet_.claims}
    assert "human_rct" in levels or "human_trial" in levels
    result = r.script("Semaglutide vs tirzepatide for weight loss", sheet_, budget)
    assert result.report["passed"] and len(result.report["attempts"]) == 1
    cited = {cid for s in result.script.sentences for cid in s.claims}
    assert {"R1", "R2"} <= cited
    assert not replay.unmatched


def test_auto_mode_skips_non_medical_topics(tmp_path):
    def handler(request):
        content = json.dumps({"is_medical": False, "subjects": [], "focus_terms": []})
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}], "usage": {}})

    from video_studio.research.llm import OpenRouterChat

    r = offline_researcher(OpenRouterChat("k", client=httpx.Client(transport=httpx.MockTransport(handler))))
    r = Researcher(ResearchConfig("auto", r.config.models, 0.5, 300, 0.7), r.chat, r.http)
    sheet_, _ = _research("How tides are created by the moon", tmp_path / "research.json", r, lambda _d: None)
    assert sheet_ is None and not (tmp_path / "research.json").exists()


def test_medical_regex_overrides_entity_agent(tmp_path):
    def handler(request):
        content = json.dumps({"is_medical": False, "subjects": [{"name": "BPC-157", "kind": "peptide"}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}], "usage": {}})

    from video_studio.research.llm import OpenRouterChat

    r = offline_researcher(OpenRouterChat("k", client=httpx.Client(transport=httpx.MockTransport(handler))))
    r = Researcher(ResearchConfig("auto", r.config.models, 0.5, 300, 0.7), r.chat, r.http)
    assert r.decide("BPC-157 for tendons", r.budget()).active


def _blocked_job_dir(job):
    job.mkdir(parents=True, exist_ok=True)
    (job / "research.json").write_text(sheet().model_dump_json())
    chat, _ = chat_with({"write": [BAD, BAD], "verify": [verdicts(4), verdicts(4)]})
    return offline_researcher(chat)


def test_blocked_script_fails_before_any_media(tmp_path):
    job = tmp_path / "job"
    r = _blocked_job_dir(job)
    with pytest.raises(GuardrailBlocked):
        run_pipeline("BPC-157", job, providers(r), get_settings())
    report = json.loads((job / "verification.json").read_text())
    assert report["passed"] is False and len(report["attempts"]) == 2
    assert not (job / "script.json").exists() and not (job / "media.json").exists()


@pytest.mark.db
def test_blocked_job_fails_with_user_facing_error(client, make_tenant, monkeypatch):
    from video_studio import jobs
    from video_studio.db import Job, JobStatus, session_scope
    from video_studio.storage import job_dir

    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)
    tenant_id, h = make_tenant("research-block")
    job_id = client.post("/v1/jobs", json={"topic": "BPC-157 for healing"}, headers=h).json()["id"]
    s = get_settings()
    r = _blocked_job_dir(job_dir(s.data_dir, uuid.UUID(tenant_id), uuid.UUID(job_id)))
    status = jobs.execute(uuid.UUID(job_id), s, providers(r), final_attempt=False)
    assert status == JobStatus.FAILED  # not retried: a guardrail block is final
    with session_scope() as db:
        error = db.get(Job, uuid.UUID(job_id)).error
    assert error.startswith("Research guardrails blocked this video") and "protocol" in error


@pytest.mark.db
def test_files_endpoint_lists_research_files_only_when_present(client, make_tenant, monkeypatch):
    from tests.test_api import _finish

    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)
    tenant_id, h = make_tenant("research-files")
    plain = client.post("/v1/jobs", json={"topic": "Tides"}, headers=h).json()["id"]
    researched = client.post("/v1/jobs", json={"topic": "BPC-157"}, headers=h).json()["id"]
    s = get_settings()
    _finish(plain, s.data_dir, tenant_id)
    d = _finish(researched, s.data_dir, tenant_id)
    for name in ("research.json", "verification.json", "description.txt"):
        (d / name).write_text("{}" if name.endswith(".json") else "Sources")
    plain_files = client.get(f"/v1/jobs/{plain}/files", headers=h).json()["files"]
    files = client.get(f"/v1/jobs/{researched}/files", headers=h).json()["files"]
    assert set(plain_files) == {"output.mp4", "captions.srt", "timeline.json"}
    assert {"research.json", "verification.json", "description.txt"} <= set(files)
    got = client.get(files["research.json"].removeprefix("http://testserver"))
    assert got.status_code == 200 and got.headers["content-type"].startswith("application/json")


def test_plan_truncation_cannot_drop_the_regulatory_sentence(tmp_path):
    from video_studio.providers.base import ProviderError

    job = tmp_path / "job"
    job.mkdir()
    (job / "research.json").write_text(sheet().model_dump_json())
    sentences = [
        "In rats, BPC-157 improved tendon healing.",
        "No human trials have reported results yet.",
        "BPC-157 is not an FDA-approved drug.",
    ]
    (job / "script.json").write_text(
        json.dumps(
            {
                "title": "t",
                "sentences": sentences,
                "search_terms": ["lab"],
                "claims": [["C1"], ["C2"], ["R1"]],
                "research": True,
            }
        )
    )
    with pytest.raises(ProviderError) as exc:
        run_pipeline("BPC-157", job, providers(offline_researcher()), get_settings(), max_duration_ms=6000)
    assert not exc.value.retryable and "maximum length" in str(exc.value)
    assert not (job / "timeline.json").exists()


def _entity_chat(entities: dict):
    from video_studio.research.llm import OpenRouterChat

    def handler(request):
        content = json.dumps(entities)
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}], "usage": {}})

    return OpenRouterChat("k", client=httpx.Client(transport=httpx.MockTransport(handler)))


@pytest.mark.parametrize("kind", ["other", "condition"])
def test_a_named_substance_needs_its_regulatory_status_whatever_its_kind(kind):
    from video_studio.research.factsheet import identify
    from video_studio.research.llm import Budget

    entities = {"is_medical": False, "subjects": [{"name": "Melanotan II", "kind": kind}], "focus_terms": []}
    result = identify("Tanning shortcuts", _entity_chat(entities), "m", Budget(0.5, 300))
    assert result.is_medical and result.subjects[0].kind == "drug"


def test_auto_mode_keeps_riptides_and_tides_non_medical():
    from video_studio.research.factsheet import MEDICAL_TOPIC

    assert not MEDICAL_TOPIC.search("How riptides form and how to escape them")
    assert MEDICAL_TOPIC.search("What kisspeptin does") and MEDICAL_TOPIC.search("NAD+ and ageing")


def test_unresearched_script_that_turns_out_medical_fails(tmp_path):
    from video_studio.providers.base import ProviderError, Script

    class Injected(DeterministicScriptProvider):
        def generate(self, topic):
            return Script(
                title="A cooking video",
                sentences=["Today we talk about BPC-157.", "It is popular.", "That is all."],
                search_terms=["kitchen"],
            )

    r = offline_researcher(_entity_chat({"is_medical": False, "subjects": [], "focus_terms": []}))
    r = Researcher(ResearchConfig("auto", r.config.models, 0.5, 300, 0.7), r.chat, r.http)
    p = Providers(Injected(), ProceduralMediaProvider(), EspeakTTS(), research=r)
    with pytest.raises(ProviderError, match="medical subject") as exc:
        run_pipeline("A cooking video, not medical", tmp_path / "job", p, get_settings())
    assert not exc.value.retryable and not (tmp_path / "job" / "script.json").exists()


def test_unresearched_medical_ignores_ordinary_scripts():
    from video_studio.research import unresearched_medical

    assert unresearched_medical(["How tides are created by the moon", "Add 5 g of salt.", "ocean waves"]) is None
    assert unresearched_medical(["Take 5 mg before bed"]) == "it states a medical dose"
    assert unresearched_medical(["SEC9MARKER7f3amab overview"]) == "it names a regulated substance"
    assert unresearched_medical(["Use clean syringes only"]) == "it gives an injection instruction"
