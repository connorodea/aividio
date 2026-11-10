"""Writer -> verifier -> rules loop: pass, one rewrite, and the user-facing block after a failed rewrite."""

import json

import httpx
import pytest

from video_studio.research import FactSheet, from_settings
from video_studio.research.factsheet import MEDICAL_TOPIC, Claim, Regulatory, Subject, _label_preclinical
from video_studio.research.llm import Budget, OpenRouterChat
from video_studio.research.script import GuardrailBlocked, guarded_script, script_json, to_script
from video_studio.research.sources import Source

MODELS = {"research": "m", "script": "m", "verify": "m"}


def sheet() -> FactSheet:
    src = Source(
        id="PMID:1",
        kind="pubmed",
        subject="BPC-157",
        title="Tendon healing in rats",
        year=2019,
        url="https://pubmed.ncbi.nlm.nih.gov/1/",
        evidence_level="animal",
        level_basis="mesh",
        excerpt="In rats, BPC 157 improved tendon healing.",
    )
    fda = Source(
        id="FDA-SEARCH:BPC-157",
        kind="fda_search",
        subject="BPC-157",
        title="no approval",
        url="https://x",
        evidence_level="regulatory",
        level_basis="regulator",
        excerpt="none",
    )
    return FactSheet(
        topic="BPC-157",
        generated_at="2026-10-24T00:00:00+00:00",
        models=MODELS,
        subjects=[Subject(name="BPC-157", kind="peptide")],
        focus_terms=[],
        regulatory=[
            Regulatory(subject="BPC-157", fda_status="not_approved", brands=[], claim_id="R1", sources=[fda.id])
        ],
        claims=[
            Claim(
                id="R1",
                text="BPC-157 is not an FDA-approved drug.",
                sources=[fda.id],
                evidence_level="regulatory",
                kind="regulatory",
            ),
            Claim(
                id="C1",
                text="In rats, BPC-157 improved tendon healing.",
                sources=["PMID:1"],
                evidence_level="animal",
                kind="finding",
            ),
            Claim(
                id="C2",
                text="No human trials of BPC-157 have reported results.",
                sources=["PMID:1"],
                evidence_level="review",
                kind="finding",
            ),
        ],
        sources={src.id: src, fda.id: fda},
    )


GOOD = {
    "title": "BPC-157: what the evidence says",
    "sentences": [
        {"text": "Here is what the research on BPC-157 actually shows.", "claims": []},
        {"text": "BPC-157 is not an FDA-approved drug.", "claims": ["R1"]},
        {"text": "In rats, it improved tendon healing.", "claims": ["C1"]},
        {"text": "No human trials have reported results yet.", "claims": ["C2"]},
    ],
    "search_terms": ["laboratory research"],
}
# Baseline script 5's protocol line, cited to a real claim so only the deterministic rules can catch it.
BAD = {
    **GOOD,
    "sentences": [
        *GOOD["sentences"][:3],
        {"text": "Typical protocols involve injecting it before bed.", "claims": ["C2"]},
    ],
}


def verdicts(n: int, overrides: dict | None = None) -> dict:
    rows = [
        {"index": i, "verdict": "framing" if i == 0 else "supported", "rewrite": None, "reason": "ok"} for i in range(n)
    ]
    for i, v in (overrides or {}).items():
        rows[i] = {**rows[i], **v}
    return {"sentences": rows}


def chat_with(responses: dict[str, list[dict]]):
    """Fake OpenRouter: answers by system prompt (writer / verifier) from per-agent queues."""
    calls: list[str] = []

    def handler(request):
        body = json.loads(request.content)
        agent = "verify" if body["messages"][0]["content"].startswith("You are a strict") else "write"
        calls.append(agent)
        content = json.dumps(responses[agent].pop(0))
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}], "usage": {"cost": 0.001}})

    return OpenRouterChat("k", client=httpx.Client(transport=httpx.MockTransport(handler))), calls


def test_passes_first_time():
    chat, calls = chat_with({"write": [GOOD], "verify": [verdicts(4)]})
    result = guarded_script("BPC-157", sheet(), chat, MODELS, Budget(1, 60), 0.7)
    assert calls == ["write", "verify"] and result.report["passed"]
    assert to_script(result.script).sentences[1] == "BPC-157 is not an FDA-approved drug."
    assert script_json(result.script, "openrouter")["claims"] == [[], ["R1"], ["C1"], ["C2"]]


def test_verifier_rewrite_and_removal_are_applied():
    extra = {
        **GOOD,
        "sentences": [
            *GOOD["sentences"],
            {"text": "It heals everyone fast.", "claims": ["C1"]},
            {"text": "In rats it improved tendon healing and joint pain.", "claims": ["C1"]},
        ],
    }
    v = verdicts(
        6,
        {
            4: {"verdict": "unsupported", "reason": "not in claim"},
            5: {"verdict": "partial", "rewrite": "In rats, it improved tendon healing."},
        },
    )
    chat, _ = chat_with({"write": [extra], "verify": [v]})
    result = guarded_script("BPC-157", sheet(), chat, MODELS, Budget(1, 60), 0.6)
    actions = [r["action"] for r in result.report["attempts"][0]["sentences"]]
    assert actions == ["kept", "kept", "kept", "kept", "removed", "rewritten"]
    assert result.script.sentences[-1].text == "In rats, it improved tendon healing."


def test_rule_failure_triggers_one_rewrite_with_feedback():
    chat, calls = chat_with({"write": [BAD, GOOD], "verify": [verdicts(4), verdicts(4)]})
    result = guarded_script("BPC-157", sheet(), chat, MODELS, Budget(1, 60), 0.7)
    assert calls == ["write", "verify", "write", "verify"]
    first = result.report["attempts"][0]["violations"]
    assert any("protocol" in v for v in first) and any("injection_instruction" in v for v in first)


def test_second_failure_blocks_with_user_facing_reason():
    chat, _ = chat_with({"write": [BAD, BAD], "verify": [verdicts(4), verdicts(4)]})
    with pytest.raises(GuardrailBlocked) as exc:
        guarded_script("BPC-157", sheet(), chat, MODELS, Budget(1, 60), 0.7)
    assert not exc.value.retryable
    assert str(exc.value).startswith("Research guardrails blocked this video")
    assert "protocol" in str(exc.value) and exc.value.report["passed"] is False
    assert len(exc.value.report["attempts"]) == 2


def test_low_coverage_blocks():
    v = verdicts(4, {2: {"verdict": "unsupported"}, 3: {"verdict": "unsupported"}})
    chat, _ = chat_with({"write": [GOOD, GOOD], "verify": [v, v]})
    with pytest.raises(GuardrailBlocked) as exc:
        guarded_script("BPC-157", sheet(), chat, MODELS, Budget(1, 60), 0.7)
    assert "could be verified" in str(exc.value)


def test_missing_verdict_counts_as_unsupported():
    v = {"sentences": verdicts(4)["sentences"][:3]}
    chat, _ = chat_with({"write": [GOOD], "verify": [v]})
    result = guarded_script("BPC-157", sheet(), chat, MODELS, Budget(1, 60), 0.7)
    assert result.report["attempts"][0]["sentences"][3]["action"] == "removed"


def test_framing_verdict_on_cited_sentence_is_not_kept():
    v = verdicts(4, {2: {"verdict": "framing"}})
    chat, _ = chat_with({"write": [GOOD], "verify": [v]})
    result = guarded_script("BPC-157", sheet(), chat, MODELS, Budget(1, 60), 0.7)
    assert result.report["attempts"][0]["sentences"][2]["action"] == "removed"


def test_preclinical_claims_are_labelled():
    assert _label_preclinical("It sped healing.", "animal") == "In animal studies, it sped healing."
    assert _label_preclinical("It raised collagen.", "in_vitro") == "In laboratory cell studies, it raised collagen."
    assert _label_preclinical("In rats, it sped healing.", "animal") == "In rats, it sped healing."
    assert _label_preclinical("BPC-157 sped healing.", "animal") == "In animal studies, BPC-157 sped healing."
    assert _label_preclinical("It sped healing.", "human_rct") == "It sped healing."


def test_context_claims_need_no_preclinical_label():
    from video_studio.research.factsheet import is_context
    from video_studio.research.rules import check_script

    # sample 5: a WADA statement cited to an in-vitro doping-lab paper must not need an "in cells" label
    wada = "The administration of GHRH and its synthetic analogs, including CJC-1295, is prohibited by WADA."
    assert is_context(wada) and is_context("BPC 157 has been offered for sale on many websites.")
    assert not is_context("In rats, BPC-157 improved tendon healing despite lacking FDA approval.")
    fs = sheet()
    fs.claims.append(Claim(id="C3", text=wada, sources=["PMID:1"], evidence_level="in_vitro", kind="context"))
    assert fs.claim_map()["C3"][1] == "context"
    script = [
        ("Here is the evidence.", []),
        ("BPC-157 is not an FDA-approved drug.", ["R1"]),
        ("WADA prohibits GHRH analogs such as CJC-1295.", ["C3"]),
    ]
    assert check_script(script, fs.claim_map(), fs.required_claims()) == []


def test_permissive_regulatory_claims_are_recognised():
    from video_studio.research.factsheet import _PERMISSIVE

    # verbatim from PMID 40005999 as synthesised in samples 1 and 2
    assert _PERMISSIVE.search(
        "BPC 157 was temporarily banned by WADA in 2022, but it is not currently listed as banned."
    )
    assert _PERMISSIVE.search("It is legal to use in sports.")
    assert not _PERMISSIVE.search("GHRH analogs, including CJC-1295, are prohibited by the World Anti-Doping Agency.")


def test_medical_topic_regex():
    assert MEDICAL_TOPIC.search("CJC-1295 and ipamorelin stack explained")
    assert MEDICAL_TOPIC.search("GHK-Cu copper peptide for skin")
    assert not MEDICAL_TOPIC.search("How tides are created by the moon")


def test_from_settings_modes(tmp_path):
    from video_studio.config import Settings
    from video_studio.providers.base import ProviderError

    base = {"data_dir": tmp_path, "openrouter_api_key": "k"}
    assert from_settings(Settings(**base, research="off", script_provider="openrouter")) is None
    assert from_settings(Settings(**base, research="auto", script_provider="deterministic")) is None
    with pytest.raises(ProviderError):
        from_settings(Settings(**base, research="on", script_provider="deterministic"))
    with pytest.raises(ProviderError):
        from_settings(Settings(data_dir=tmp_path, openrouter_api_key="", research="auto", script_provider="openrouter"))
    r = from_settings(Settings(**base, research="auto", script_provider="openrouter", research_verify_model="v"))
    # The unset research roles follow openrouter_model, which defaults to Haiku 5.5 (UPS-686).
    assert r.config.models == {
        "research": "anthropic/claude-haiku-5.5",
        "script": "anthropic/claude-haiku-5.5",
        "verify": "v",
    }
    assert r.http._cache_dir == tmp_path / "research-cache"


def test_synthesis_drops_claims_whose_numbers_are_not_in_their_sources():
    from video_studio.research.factsheet import EntityResult, Subject, synthesize

    src = (
        sheet()
        .sources["PMID:1"]
        .model_copy(update={"excerpt": "In rats, BPC 157 improved tendon healing by 40% over three weeks."})
    )
    claims = {
        "claims": [
            {"text": "In rats, BPC-157 improved tendon healing by 40% over 3 weeks.", "sources": ["PMID:1"]},
            {"text": "In rats, BPC-157 cut healing time by 70%.", "sources": ["PMID:1"]},
        ]
    }

    def handler(request):
        content = json.dumps(claims)
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}], "usage": {"cost": 0.001}})

    chat = OpenRouterChat("k", client=httpx.Client(transport=httpx.MockTransport(handler)))
    entities = EntityResult(is_medical=True, subjects=[Subject(name="BPC-157", kind="peptide")])
    kept, dropped = synthesize("BPC-157", entities, {"PMID:1": src}, [], chat, "m", Budget(1, 60))
    assert [c.text for c in kept] == ["In rats, BPC-157 improved tendon healing by 40% over 3 weeks."]
    assert dropped == [
        {"text": "In rats, BPC-157 cut healing time by 70%.", "reason": "numbers not in the cited sources: 70"}
    ]
