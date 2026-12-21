"""Custom-script jobs and OpenAI-compatible LLM scripts (features mapped from MoneyPrinterTurbo)."""

import json
import uuid
from unittest import mock

import httpx
import pytest

from video_studio.config import Settings, get_settings
from video_studio.pipeline import Providers, build_providers, run_pipeline
from video_studio.providers.base import ProviderError, Script
from video_studio.providers.offline import EspeakTTS, ProceduralMediaProvider
from video_studio.providers.openrouter_script import OpenRouterScriptProvider
from video_studio.script_text import CustomScriptProvider

SCRIPT = (
    "The moon pulls on the ocean every day. That pull makes a bulge of water. "
    "As Earth turns, coasts pass through the bulge. So the tide rises and falls twice a day."
)
MEDICAL = "BPC-157 heals tendons fast. Inject 250 mcg daily for best results."


class _Refuse:
    """A researcher that must never be asked anything: custom scripts skip the research stage."""

    def __getattr__(self, name):
        raise AssertionError(f"research.{name} called for a custom script")


def _providers(script, research=None) -> Providers:
    return Providers(script, ProceduralMediaProvider(), EspeakTTS(), research=research)


# --- pipeline -----------------------------------------------------------------------------------------------


def test_medical_custom_script_is_refused_before_media(tmp_path):
    with pytest.raises(ProviderError, match="Scripts you write are not fact-checked") as exc:
        run_pipeline("Tendon healing", tmp_path, _providers(CustomScriptProvider(MEDICAL)), Settings())
    assert exc.value.retryable is False
    assert not (tmp_path / "script.json").exists() and not (tmp_path / "media").exists()


def test_custom_script_skips_research_even_when_configured(tmp_path):
    with pytest.raises(ProviderError, match="Scripts you write"):
        run_pipeline("Tendon healing", tmp_path, _providers(CustomScriptProvider(MEDICAL), _Refuse()), Settings())


def test_research_off_lets_operator_disable_the_refusal(tmp_path, monkeypatch):
    stop = RuntimeError("past the script stage")
    monkeypatch.setattr(ProceduralMediaProvider, "fetch", mock.Mock(side_effect=stop))
    with pytest.raises(RuntimeError, match="past the script stage"):
        run_pipeline("x topic", tmp_path, _providers(CustomScriptProvider(MEDICAL)), Settings(research="off"))
    assert json.loads((tmp_path / "script.json").read_text())["provider"] == "custom"


def test_openai_compatible_medical_script_is_refused(tmp_path):
    class Fake:
        name = "openai_compatible"

        def generate(self, topic):
            return Script("Peptides", MEDICAL.split(". "), ["gym"])

    with pytest.raises(ProviderError, match="VS_SCRIPT_PROVIDER=openrouter"):
        run_pipeline("Peptides", tmp_path, _providers(Fake()), Settings())


@pytest.mark.render
def test_custom_script_renders_users_words(tmp_path):
    summary = run_pipeline("How tides work", tmp_path, _providers(CustomScriptProvider(SCRIPT)), Settings())
    script = json.loads((tmp_path / "script.json").read_text())
    assert script["provider"] == "custom" and script["title"] == "How tides work"
    assert script["sentences"][0] == "The moon pulls on the ocean every day."
    assert len(script["sentences"]) == 4 and summary["scenes"] == 4
    assert (summary["width"], summary["height"]) == (1080, 1920)
    srt = (tmp_path / "captions.srt").read_text().lower()
    assert "moon" in srt and "tide" in srt


# --- OpenAI-compatible endpoint -----------------------------------------------------------------------------


def test_openai_compatible_settings_build_a_named_provider():
    with pytest.raises(ProviderError, match="VS_LLM_BASE_URL"):
        build_providers(Settings(script_provider="openai_compatible"))
    p = build_providers(
        Settings(script_provider="openai_compatible", llm_base_url="http://localhost:11434/v1", llm_model="qwen")
    )
    assert p.script.name == "openai_compatible" and p.research is None


def test_openai_compatible_request_shape_and_errors():
    seen = []
    body = {"title": "T", "sentences": ["a b.", "c d.", "e f."], "search_terms": ["x"]}

    def handler(request):
        seen.append(request)
        if len(seen) == 1:
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(body)}}]})
        return httpx.Response(401)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        p = OpenRouterScriptProvider(
            "", "qwen", client=client, base_url="http://box:11434/v1/", name="openai_compatible", label="box"
        )
        assert p.generate("topic").sentences == ["a b.", "c d.", "e f."]
        with pytest.raises(ProviderError, match="^box responded with HTTP 401") as exc:
            p.generate("topic")
    assert exc.value.retryable is False
    assert str(seen[0].url) == "http://box:11434/v1/chat/completions"
    assert "authorization" not in seen[0].headers  # no key: none sent (local Ollama)
    assert json.loads(seen[0].content)["model"] == "qwen"


# --- API ----------------------------------------------------------------------------------------------------


@pytest.fixture
def no_enqueue(monkeypatch):
    calls = []
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: calls.append(job_id))
    return calls


@pytest.mark.db
def test_api_validation(client, make_tenant, no_enqueue):
    _, h = make_tenant()
    for bad in ("short", "x" * 5001, "... !!! ??? ... !!! ???", "Go. " * 41):
        assert client.post("/v1/jobs", json={"topic": "tides", "script": bad}, headers=h).status_code == 422
    up = {"source_upload_id": str(uuid.uuid4()), "script": SCRIPT}
    assert client.post("/v1/jobs", json=up, headers=h).status_code == 422
    assert no_enqueue == []


@pytest.mark.db
def test_api_stores_script_with_isolation_and_idempotency(client, make_tenant, no_enqueue):
    _, ha = make_tenant("a")
    _, hb = make_tenant("b")
    key = {**ha, "Idempotency-Key": "script-1"}
    r = client.post("/v1/jobs", json={"topic": "How tides work", "script": f"  {SCRIPT}  "}, headers=key)
    assert r.status_code == 202, r.text
    job = r.json()
    assert job["options"] == {"script": SCRIPT} and len(no_enqueue) == 1
    again = client.post("/v1/jobs", json={"topic": "How tides work", "script": SCRIPT}, headers=key)
    assert again.json()["id"] == job["id"] and len(no_enqueue) == 1
    other = {"topic": "How tides work", "script": SCRIPT + " Extra line here."}
    assert client.post("/v1/jobs", json=other, headers=key).status_code == 409
    assert client.post("/v1/jobs", json={"topic": "How tides work"}, headers=key).status_code == 409
    assert client.get(f"/v1/jobs/{job['id']}", headers=hb).status_code == 404
    assert client.get(f"/v1/jobs/{job['id']}/files", headers=hb).status_code == 404
    plain = client.post("/v1/jobs", json={"topic": "How tides work"}, headers=ha).json()
    assert plain["options"] is None


@pytest.mark.db
def test_worker_swaps_in_the_custom_script(make_tenant, no_enqueue, monkeypatch):
    from video_studio import jobs
    from video_studio.db import Job, session_scope

    tenant_id, _ = make_tenant()
    with session_scope() as db:
        job = Job(tenant_id=uuid.UUID(tenant_id), topic="How tides work", options={"script": SCRIPT})
        db.add(job)
        db.flush()
        job_id = job.id
    seen = {}

    def fake_run(topic, directory, providers, settings, **kw):
        seen.update(script=providers.script, director=providers.director)
        raise ProviderError("stop here", retryable=False)

    monkeypatch.setattr(jobs, "run_pipeline", fake_run)
    base = Providers(mock.Mock(name="script"), ProceduralMediaProvider(), EspeakTTS(), director=mock.Mock())
    jobs.execute(job_id, get_settings(), base, final_attempt=True)
    assert isinstance(seen["script"], CustomScriptProvider) and seen["director"] is None
