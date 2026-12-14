"""Per-job visuals (VS-11-007): "ai" buys AI images/clips, "stock" uses free stock only and makes no paid media call."""

import uuid
from unittest import mock

import pytest

from video_studio.config import Settings, get_settings
from video_studio.pipeline import (
    VisualsChoice,
    build_director,
    build_providers,
    default_visuals,
    resolve_visuals,
    visuals_catalog,
)

PAID = [
    "video_studio.providers.replicate.ReplicateClient",
    "video_studio.providers.replicate.ReplicateImageProvider",
    "video_studio.providers.replicate.ReplicateVideoProvider",
    "video_studio.providers.fal.FalClient",
    "video_studio.providers.fal.FalImageProvider",
    "video_studio.providers.fal.FalVideoProvider",
    "video_studio.director.media.ReplicateImages",
    "video_studio.director.media.FalImages",
    "video_studio.director.media.OpenRouterImages",
]


class PaidCall(AssertionError):
    pass


@pytest.fixture
def paid_guard(monkeypatch):
    """Every paid media class fails the test the moment it is built (so it can never send a request)."""
    calls: list[str] = []
    for target in PAID:
        module, name = target.rsplit(".", 1)

        def boom(*_a, _name=name, **_kw):
            calls.append(_name)
            raise PaidCall(f"paid media provider {_name} was used")

        monkeypatch.setattr(f"{module}.{name}", boom)
    return calls


def _ai_settings(tmp_path, **kw) -> Settings:
    base = {
        "data_dir": tmp_path,
        "media_provider": "replicate",
        "replicate_api_token": "r",
        "fal_api_key": "f",
        "pexels_api_key": "",
        "pixabay_api_key": "",
    }
    return Settings(**{**base, **kw})


# --- resolution ---------------------------------------------------------------------------------------------------


def test_default_is_ai_only_on_an_ai_server(tmp_path):
    assert default_visuals(_ai_settings(tmp_path)) == "ai"
    assert default_visuals(Settings(data_dir=tmp_path, media_provider="pexels")) == "stock"
    assert default_visuals(Settings(data_dir=tmp_path, media_provider="procedural")) == "stock"


def test_resolve_visuals(tmp_path):
    ai = _ai_settings(tmp_path)
    assert resolve_visuals(ai, None) == VisualsChoice(None, "ai")
    assert resolve_visuals(ai, "stock") == VisualsChoice("stock", "stock")
    assert resolve_visuals(ai, "ai") == VisualsChoice("ai", "ai")
    plain = Settings(data_dir=tmp_path, media_provider="procedural")
    fell = resolve_visuals(plain, "ai")
    assert (fell.requested, fell.used) == ("ai", "stock") and "not configured" in fell.warning
    assert fell.provenance() == {"requested": "ai", "used": "stock", "warning": fell.warning}
    assert resolve_visuals(plain, None).provenance() == {"requested": "default", "used": "stock"}
    # An AI provider without any key is not "AI available": an explicit "ai" falls back too.
    keyless = _ai_settings(tmp_path, replicate_api_token="", fal_api_key="")
    assert resolve_visuals(keyless, "ai").used == "stock"
    with pytest.raises(ValueError, match="unknown visuals"):
        resolve_visuals(ai, "free")


def test_catalog_cost_notes_come_from_the_server_prices(tmp_path):
    cat = visuals_catalog(_ai_settings(tmp_path, replicate_image_price_usd=0.004, replicate_max_usd_per_job=0.3))
    assert cat["default"] == "ai"
    ai, stock = cat["options"]
    assert ai["id"] == "ai" and ai["available"] and "$0.004 per AI image" in ai["cost_note"]
    assert "$0.30 a video" in ai["cost_note"]
    assert stock == {**stock, "id": "stock", "available": True} and "free" in stock["cost_note"]
    off = visuals_catalog(Settings(data_dir=tmp_path, media_provider="procedural"))
    assert off["default"] == "stock" and not off["options"][0]["available"]


# --- provider wiring ----------------------------------------------------------------------------------------------


def test_stock_on_an_ai_server_builds_no_paid_provider(tmp_path, paid_guard):
    s = _ai_settings(tmp_path)
    assert build_providers(s, visuals="stock").media.name == "procedural"
    assert build_providers(_ai_settings(tmp_path, pexels_api_key="p"), visuals="stock").media.name == "pexels"
    both = build_providers(_ai_settings(tmp_path, pexels_api_key="p", pixabay_api_key="x"), visuals="stock")
    assert both.media.name == "pixabay+pexels"
    assert paid_guard == []
    with pytest.raises(PaidCall):  # the guard is live: the default on this server is paid AI
        build_providers(s)
    assert paid_guard


def test_ai_keeps_the_current_paid_chain(tmp_path):
    s = _ai_settings(tmp_path, fal_api_key="")
    assert build_providers(s).media.name == "replicate_video+replicate_image+procedural"
    assert build_providers(s, visuals="ai").media.name == "replicate_video+replicate_image+procedural"


def test_explicit_choice_on_a_procedural_server_uses_stock_keys(tmp_path):
    s = Settings(data_dir=tmp_path, media_provider="procedural", pexels_api_key="p", pixabay_api_key="")
    assert build_providers(s).media.name == "procedural"  # no choice: unchanged
    assert build_providers(s, visuals="stock").media.name == "pexels"
    assert build_providers(s, visuals="ai").media.name == "pexels"  # ai is not configured: stock


def test_stock_director_gets_no_image_generators(tmp_path, paid_guard):
    s = _ai_settings(tmp_path, openrouter_api_key="o", pexels_api_key="p")
    deps = build_director(s, None, visuals="stock")
    assert (deps.images, deps.images_backup, deps.images_fallback) == (None, None, None)
    assert deps.stock is not None and paid_guard == []


# --- full job: stock makes zero paid media calls ------------------------------------------------------------------


@pytest.fixture
def ai_server(monkeypatch, tmp_path):
    for k, v in {
        "VS_MEDIA_PROVIDER": "replicate",
        "VS_REPLICATE_API_TOKEN": "r-test",
        "VS_FAL_API_KEY": "f-test",
        "VS_PEXELS_API_KEY": "",
        "VS_PIXABAY_API_KEY": "",
        "VS_DATA_DIR": str(tmp_path),
    }.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()
    yield get_settings()
    get_settings.cache_clear()


def _job(make_tenant, options):
    from video_studio.db import Job, session_scope

    tenant_id, _ = make_tenant()
    with session_scope() as db:
        job = Job(tenant_id=uuid.UUID(tenant_id), topic="How bees make honey", options=options)
        db.add(job)
        db.flush()
        return job.id


def _finished(job_id):
    from video_studio.db import Job, session_scope

    with session_scope() as db:
        job = db.get(Job, job_id)
        return job.status.value, job.result, job.error


@pytest.mark.db
def test_stock_job_on_an_ai_server_renders_with_zero_paid_media_calls(make_tenant, ai_server, paid_guard):
    from video_studio import jobs

    job_id = _job(make_tenant, {"visuals": "stock"})
    jobs.execute(job_id, ai_server, None, True)
    status, result, error = _finished(job_id)
    assert status == "succeeded", error
    assert paid_guard == []
    assert result["visuals"]["requested"] == "stock"
    assert result["visuals"]["used"] == "stock"
    assert result["visuals"]["scenes"] and all(s["source"] == "procedural" for s in result["visuals"]["scenes"])
    # The test server has no effects pack, which warns about plain transitions; nothing may warn about visuals.
    assert [w for w in result.get("warnings", []) if "plain transitions" not in w] == []
    media = (jobs.job_dir(ai_server.data_dir, *_ids(job_id)) / "media.json").read_text()
    assert "replicate" not in media and "fal" not in media


def _ids(job_id):
    from video_studio.db import Job, session_scope

    with session_scope() as db:
        job = db.get(Job, job_id)
        return job.tenant_id, job.id


@pytest.mark.db
def test_default_job_on_an_ai_server_still_buys_ai(make_tenant, ai_server, paid_guard):
    """Control for the test above: with no choice the same server goes to the paid providers."""
    from video_studio import jobs

    job_id = _job(make_tenant, None)
    assert jobs.execute(job_id, ai_server, None, True) == jobs.JobStatus.FAILED
    assert paid_guard == ["ReplicateClient"]  # the guard fired: the default is unchanged (paid AI)
    status, _, error = _finished(job_id)
    assert status == "failed" and error == "internal error: PaidCall"


@pytest.mark.db
def test_ai_job_on_a_server_without_ai_falls_back_with_a_warning(make_tenant, monkeypatch):
    from video_studio import jobs, pipeline

    get_settings.cache_clear()
    settings = get_settings()  # the test env: VS_MEDIA_PROVIDER=procedural
    job_id = _job(make_tenant, {"visuals": "ai"})
    monkeypatch.setattr(jobs, "run_pipeline", lambda *a, **kw: {"duration_ms": 1000, "size_bytes": 1})
    monkeypatch.setattr(pipeline, "build_director", mock.Mock())
    jobs.execute(job_id, settings, None, True)
    status, result, _ = _finished(job_id)
    assert status == "succeeded"
    assert result["visuals"]["used"] == "stock" and result["visuals"]["requested"] == "ai"
    assert result["warnings"] == [result["visuals"]["warning"]] and "not configured" in result["warnings"][0]


# --- API ----------------------------------------------------------------------------------------------------------


@pytest.fixture
def no_enqueue(monkeypatch):
    calls = []
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: calls.append(job_id))
    return calls


@pytest.mark.db
def test_api_job_visuals(client, make_tenant, no_enqueue):
    _, h = make_tenant()
    r = client.post("/v1/jobs", json={"topic": "How tides work", "visuals": "stock"}, headers=h)
    assert r.status_code == 202, r.text
    assert r.json()["options"] == {"visuals": "stock"}
    bad = client.post("/v1/jobs", json={"topic": "How tides work", "visuals": "free"}, headers=h)
    assert bad.status_code == 422 and "visuals" in bad.text
    upload = client.post("/v1/jobs", json={"source_upload_id": str(uuid.uuid4()), "visuals": "ai"}, headers=h)
    assert upload.status_code == 422 and "visuals apply only" in upload.text
    plain = client.post("/v1/jobs", json={"topic": "How tides work"}, headers=h).json()
    assert plain["options"] is None
    key = {**h, "Idempotency-Key": "vis-1"}
    first = client.post("/v1/jobs", json={"topic": "How tides work", "visuals": "ai"}, headers=key)
    assert first.status_code == 202
    again = client.post("/v1/jobs", json={"topic": "How tides work", "visuals": "ai"}, headers=key)
    assert again.json()["id"] == first.json()["id"]
    other = client.post("/v1/jobs", json={"topic": "How tides work", "visuals": "stock"}, headers=key)
    assert other.status_code == 409 and "visuals" in other.text


@pytest.mark.db
def test_api_batch_visuals(client, make_tenant, no_enqueue):
    _, h = make_tenant()
    body = {"name": "b", "topics": ["How tides work", "Why the sea is salty"], "visuals": "stock"}
    r = client.post("/v1/batches", json=body, headers=h)
    assert r.status_code == 202, r.text
    assert [j["options"] for j in r.json()["jobs"]] == [{"visuals": "stock"}] * 2
    bad = client.post("/v1/batches", json={**body, "visuals": "AI"}, headers=h)
    assert bad.status_code == 422


@pytest.mark.db
def test_api_lists_visuals(client, make_tenant):
    _, h = make_tenant()
    r = client.get("/v1/visuals", headers=h)
    assert r.status_code == 200
    body = r.json()
    assert body["default"] == "stock"  # the test server is procedural
    assert [o["id"] for o in body["options"]] == ["ai", "stock"]
    assert client.get("/v1/visuals").status_code == 401


# --- CLI ----------------------------------------------------------------------------------------------------------


def test_cli_visuals_flag(monkeypatch, capsys, tmp_path):
    from video_studio import cli

    seen = {}

    class C:
        def create_job(self, topic, key=None, template="bold", **kw):
            seen["job"] = kw
            raise SystemExit(0)

        def create_batch(self, name, topics, template="bold", **kw):
            seen["batch"] = kw
            raise SystemExit(0)

        def visuals(self):
            stock = {"id": "stock", "name": "Free stock", "available": True, "cost_note": "free"}
            return {"default": "ai", "options": [stock]}

    monkeypatch.setattr(cli, "_client", lambda: C())
    with pytest.raises(SystemExit):
        cli.main(["make", "How tides work", "--visuals", "stock"])
    assert seen["job"]["visuals"] == "stock"
    with pytest.raises(SystemExit) as bad:
        cli.main(["make", "How tides work", "--visuals", "free"])
    assert bad.value.code == 2 and "job" in seen
    topics = tmp_path / "topics.txt"
    topics.write_text("How tides work\n")
    with pytest.raises(SystemExit):
        cli.main(["batch", str(topics), "--visuals", "stock"])
    assert seen["batch"]["visuals"] == "stock"
    assert cli.main(["visuals"]) == 0
    assert "Free stock" in capsys.readouterr().out
