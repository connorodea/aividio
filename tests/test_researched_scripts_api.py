"""HTTP API, GraphQL, job failure, and tenant-isolation tests for VS-15-004 researched script mode.

Uses recorded HTTP/LLM replies (zero live calls) against real Postgres (:55432).
"""

from __future__ import annotations

import uuid

import httpx
import pytest

import video_studio.api  # noqa: F401
from tests.research_fixtures import researcher
from tests.test_researched_scripts import MODELS, TOPIC, _chat_queue, _general_sheet, _reference_outline
from video_studio import jobs, researched_scripts_api
from video_studio.config import get_settings
from video_studio.db import Job, JobStatus, session_scope
from video_studio.pipeline import Providers
from video_studio.providers.offline import DeterministicScriptProvider, EspeakTTS, ProceduralMediaProvider
from video_studio.research import ResearchConfig, Researcher
from video_studio.research.http import CachedHttp
from video_studio.storage import job_dir


@pytest.mark.db
def test_researched_scripts_api_generate_rubric_render_graphql_and_tenant_isolation(
    client, make_tenant, monkeypatch, tmp_path
):
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)
    _, auth_a = make_tenant(f"rs-a-{uuid.uuid4().hex[:8]}")
    _, auth_b = make_tenant(f"rs-b-{uuid.uuid4().hex[:8]}")

    def _recorded_factory(*, settings, tenant_id, domain):
        r, _ = researcher("psych_loss_aversion", tmp_path / f"cache-{uuid.uuid4().hex[:6]}", mode="on")
        return Researcher(
            ResearchConfig("on", r.config.models, 0.5, 300, 0.7, domain=domain),
            r.chat,
            r.http,
        )

    monkeypatch.setattr(researched_scripts_api, "_RESEARCHER_FACTORY", _recorded_factory)

    # Generate with reference outline -> 201 passed, study/author/year citations & rubric populated.
    resp = client.post(
        "/v1/researched-scripts/generate",
        json={
            "topic": TOPIC,
            "domain": "general",
            "outline": _reference_outline().model_dump(mode="json"),
            "strict": True,
        },
        headers=auth_a,
    )
    assert resp.status_code == 201, resp.text
    run = resp.json()
    run_id = run["id"]
    assert run["status"] == "passed" and run["domain"] == "general"
    assert run["rubric"]["passed"] is True and run["rubric"]["overall_score"] >= 9.0
    assert len(run["citations"]) == 4
    assert any(c["author"] == "Kahneman & Tversky" and c["year"] == 1979 for c in run["citations"])

    # List returns only tenant A's rows; tenant B gets empty list and 404 on direct access.
    assert any(row["id"] == run_id for row in client.get("/v1/researched-scripts", headers=auth_a).json())
    assert client.get("/v1/researched-scripts", headers=auth_b).json() == []
    assert client.get(f"/v1/researched-scripts/{run_id}", headers=auth_b).status_code == 404
    assert client.delete(f"/v1/researched-scripts/{run_id}", headers=auth_b).status_code == 404
    assert client.post(f"/v1/researched-scripts/{run_id}/render", json={}, headers=auth_b).status_code == 404
    assert client.post("/v1/researched-scripts/rubric", json={"run_id": run_id}, headers=auth_b).status_code == 404

    # Rubric endpoint re-evaluates the stored run cleanly.
    rub = client.post("/v1/researched-scripts/rubric", json={"run_id": run_id, "strict": True}, headers=auth_a)
    assert rub.status_code == 200 and rub.json()["passed"] is True

    # Render queues a real job linked to the verified run.
    ren = client.post(f"/v1/researched-scripts/{run_id}/render", json={"template": "bold"}, headers=auth_a)
    assert ren.status_code == 202, ren.text
    job_id = ren.json()["id"]
    detail = client.get(f"/v1/researched-scripts/{run_id}", headers=auth_a).json()
    assert detail["job_id"] == job_id

    # GraphQL parity: query list, detail, and rubric mutation.
    gql = client.post(
        "/v1/graphql",
        json={
            "query": """
                query($id: UUID!) {
                    researchedScripts(domain: "general") { id topic status domain claimsCount rubricScore }
                    researchedScript(runId: $id) {
                        id status title
                        citations { claimId author year study }
                        rubric { passed overallScore }
                    }
                }
            """,
            "variables": {"id": run_id},
        },
        headers=auth_a,
    )
    assert gql.status_code == 200, gql.text
    gdata = gql.json()
    assert not gdata.get("errors"), gdata
    assert any(item["id"] == run_id for item in gdata["data"]["researchedScripts"])
    assert gdata["data"]["researchedScript"]["rubric"]["passed"] is True
    assert len(gdata["data"]["researchedScript"]["citations"]) == 4

    # Cross-tenant GraphQL returns error / empty list.
    gql_b = client.post(
        "/v1/graphql",
        json={"query": "{ researchedScripts { id } }"},
        headers=auth_b,
    )
    assert gql_b.status_code == 200 and gql_b.json()["data"]["researchedScripts"] == []

    # Delete via GraphQL mutation.
    gql_del = client.post(
        "/v1/graphql",
        json={"query": "mutation($id: UUID!) { deleteResearchedScript(runId: $id) }", "variables": {"id": run_id}},
        headers=auth_a,
    )
    assert gql_del.status_code == 200 and gql_del.json()["data"]["deleteResearchedScript"] is True
    assert client.get(f"/v1/researched-scripts/{run_id}", headers=auth_a).status_code == 404


@pytest.mark.db
def test_researched_script_unsupported_claim_after_rewrite_blocks_render_and_fails_job(
    client, make_tenant, monkeypatch
):
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)
    tenant_id, auth = make_tenant(f"rs-fail-{uuid.uuid4().hex[:8]}")

    bad_draft = {
        "title": "Loss Aversion",
        "sentences": [
            {"chapter": "ch1", "text": "Why do losses linger?", "claims": []},
            {"chapter": "ch2", "text": "Kahneman & Tversky (1979) proved loss aversion (2 times).", "claims": ["C1"]},
            {
                "chapter": "ch3",
                "text": "Unsupported claim: people lose 99 percent of memory overnight.",
                "claims": ["C2"],
            },
        ],
        "search_terms": ["notebook"],
    }
    bad_verdicts = {
        "sentences": [
            {"index": 0, "verdict": "framing", "rewrite": None, "reason": "ok"},
            {"index": 1, "verdict": "supported", "rewrite": None, "reason": "ok"},
            {"index": 2, "verdict": "unsupported", "rewrite": None, "reason": "not in Zeigarnik 1927"},
        ]
    }

    def _blocked_factory(*, settings, tenant_id, domain):
        chat, _ = _chat_queue({"write": [bad_draft, bad_draft], "verify": [bad_verdicts, bad_verdicts]})
        return Researcher(
            ResearchConfig("on", MODELS, 0.5, 300, 0.7, domain="general"),
            chat,
            CachedHttp(None, client=httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(599)))),
        )

    monkeypatch.setattr(researched_scripts_api, "_RESEARCHER_FACTORY", _blocked_factory)

    # Non-strict persists the failed run with a user-facing error; render refuses it (422).
    resp = client.post(
        "/v1/researched-scripts/generate",
        json={"topic": TOPIC, "domain": "general", "fact_sheet": _general_sheet().model_dump(mode="json")},
        headers=auth,
    )
    assert resp.status_code == 201, resp.text
    failed = resp.json()
    assert failed["status"] == "failed"
    assert "after one rewrite" in failed["error"] and "unsupported_claim" in failed["error"]

    ren = client.post(f"/v1/researched-scripts/{failed['id']}/render", json={}, headers=auth)
    assert ren.status_code == 422 and "after one rewrite" in ren.text

    # Strict mode returns HTTP 422 with the user-facing reason directly.
    strict_resp = client.post(
        "/v1/researched-scripts/generate",
        json={
            "topic": TOPIC,
            "domain": "general",
            "fact_sheet": _general_sheet().model_dump(mode="json"),
            "strict": True,
        },
        headers=auth,
    )
    assert strict_resp.status_code == 422 and "after one rewrite" in strict_resp.text

    # Job execution path (POST /v1/jobs research_mode="researched") fails the job with user-facing reason.
    job_resp = client.post(
        "/v1/jobs",
        json={"topic": TOPIC, "research_mode": "researched"},
        headers=auth,
    )
    assert job_resp.status_code == 202, job_resp.text
    job_id = uuid.UUID(job_resp.json()["id"])
    settings = get_settings()
    jdir = job_dir(settings.data_dir, uuid.UUID(tenant_id), job_id)
    jdir.mkdir(parents=True, exist_ok=True)
    (jdir / "research.json").write_text(_general_sheet().model_dump_json())

    chat, _ = _chat_queue({"write": [bad_draft, bad_draft], "verify": [bad_verdicts, bad_verdicts]})
    r = Researcher(
        ResearchConfig("on", MODELS, 0.5, 300, 0.7, domain="general"),
        chat,
        CachedHttp(None, client=httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(599)))),
    )
    provs = Providers(DeterministicScriptProvider(), ProceduralMediaProvider(), EspeakTTS(), research=r)
    final_status = jobs.execute(job_id, settings, provs, final_attempt=False)
    assert final_status == JobStatus.FAILED
    with session_scope() as db:
        err = db.get(Job, job_id).error
    assert err is not None and err.startswith("Research guardrails blocked this video")
    assert "after one rewrite" in err and "unsupported_claim" in err


@pytest.mark.db
def test_researched_script_generate_with_format_profile_and_cross_tenant_source_rejected(
    client, make_tenant, monkeypatch, tmp_path
):
    _, auth_a = make_tenant(f"rs-fp-a-{uuid.uuid4().hex[:8]}")
    _, auth_b = make_tenant(f"rs-fp-b-{uuid.uuid4().hex[:8]}")

    def _recorded_factory(*, settings, tenant_id, domain):
        r, _ = researcher("psych_loss_aversion", tmp_path / f"cache-{uuid.uuid4().hex[:6]}", mode="on")
        return Researcher(
            ResearchConfig("on", r.config.models, 0.5, 300, 0.7, domain=domain),
            r.chat,
            r.http,
        )

    monkeypatch.setattr(researched_scripts_api, "_RESEARCHER_FACTORY", _recorded_factory)

    fp_payload = {
        "hook_pattern": "Ask an everyday paradox",
        "section_beats": [
            {"beat": "Relatable opening hook", "runtime_pct": 15.0},
            {"beat": "Classic study on loss aversion", "runtime_pct": 35.0},
            {"beat": "Classic study on Zeigarnik effect", "runtime_pct": 30.0},
            {"beat": "Evidence-backed plan-making takeaway study", "runtime_pct": 20.0},
        ],
        "retention_devices": ["open loop"],
        "tone_voice_notes": "Crisp and evidence-based",
        "cta": None,
        "wpm_target": 160.0,
        "visual_recipe": {
            "palette_hexes": ["#0d1017", "#f8f9fa"],
            "character_description": None,
            "scene_types": ["whiteboard"],
            "on_screen_text_density": "low",
        },
    }
    resp = client.post(
        "/v1/researched-scripts/generate",
        json={"topic": TOPIC, "domain": "general", "format_profile": fp_payload},
        headers=auth_a,
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["status"] == "passed" and resp.json()["outline"] is not None

    # Unknown or cross-tenant source_id is rejected with 404.
    miss = client.post(
        "/v1/researched-scripts/generate",
        json={"topic": TOPIC, "source_ids": ["nonexistent-source-id"]},
        headers=auth_b,
    )
    assert miss.status_code == 404
