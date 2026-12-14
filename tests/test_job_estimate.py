"""Unit and API tests for POST /v1/jobs/estimate and video_studio.estimate."""

from datetime import UTC, date, datetime

import pytest

from video_studio.config import Settings
from video_studio.estimate import estimate_job_plan
from video_studio.quotas import PLANS, Usage

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


def _usage(used: int = 0, running: int = 0) -> Usage:
    return Usage(period_start=date(2026, 12, 1), render_seconds_used=used, jobs_running=running)


def _settings(**kwargs) -> Settings:
    defaults = {
        "pipeline": "legacy",
        "script_provider": "deterministic",
        "media_provider": "procedural",
        "tts_provider": "espeak",
        "replicate_api_token": "",
        "fal_api_key": "",
        "openrouter_api_key": "",
        "fish_api_key": "",
        "deepgram_api_key": "",
    }
    defaults.update(kwargs)
    return Settings(_env_file=None, **defaults)


def test_estimate_offline_deterministic_topic_is_zero_usd():
    settings = _settings(script_provider="deterministic", media_provider="procedural", tts_provider="espeak")
    est = estimate_job_plan(
        topic="How bees make honey",
        template="bold",
        script=None,
        voice=None,
        speed=None,
        visuals=None,
        source_upload_id=None,
        voiceover_upload_id=None,
        captions=None,
        caption_style=None,
        settings=settings,
        plan=PLANS["free"],
        usage=_usage(),
        now=NOW,
        anchor_day=1,
    )
    assert est.quota.allowed is True
    assert est.quota.plan == "free"
    assert est.quota.render_seconds_remaining == PLANS["free"].monthly_render_seconds
    assert est.duration.expected_seconds is not None and est.duration.expected_seconds > 0
    assert est.duration.scenes == 6
    assert est.cost.estimated_usd == 0.0
    assert est.cost.max_usd == 0.0
    assert est.cost.reason is None


def test_estimate_script_with_replicate_derives_from_settings_prices():
    script = (
        "[ocean] The moon pulls on the ocean.\n\n"
        "[space] Earth turns through the bulge.\n\n"
        "[beach] Tides rise twice daily."
    )
    s1 = _settings(
        script_provider="deterministic",
        media_provider="replicate",
        replicate_api_token="r8_test",
        replicate_image_price_usd=0.004,
        replicate_video_price_usd=0.06,
        replicate_video_scenes=1,
        replicate_max_usd_per_job=0.50,
        tts_provider="espeak",
    )
    est1 = estimate_job_plan(
        topic="Tides",
        template="bold",
        script=script,
        voice=None,
        speed=None,
        visuals="ai",
        source_upload_id=None,
        voiceover_upload_id=None,
        captions=None,
        caption_style=None,
        settings=s1,
        plan=PLANS["pro"],
        usage=_usage(),
        now=NOW,
        anchor_day=1,
    )
    # 3 scenes * 0.004 + 1 video scene * 0.06 = 0.072
    assert est1.duration.scenes == 3
    assert est1.cost.estimated_usd == pytest.approx(0.072)
    assert est1.cost.breakdown["media"].estimated_usd == pytest.approx(0.072)
    assert est1.cost.breakdown["media"].max_usd == pytest.approx(0.50)

    # Doubling configured prices doubles the estimate (no fixed numbers) and respects cap.
    s2 = s1.model_copy(
        update={
            "replicate_image_price_usd": 0.01,
            "replicate_video_price_usd": 0.12,
            "replicate_max_usd_per_job": 0.10,
        }
    )
    est2 = estimate_job_plan(
        topic="Tides",
        template="bold",
        script=script,
        voice=None,
        speed=None,
        visuals="ai",
        source_upload_id=None,
        voiceover_upload_id=None,
        captions=None,
        caption_style=None,
        settings=s2,
        plan=PLANS["pro"],
        usage=_usage(),
        now=NOW,
        anchor_day=1,
    )
    assert est2.cost.estimated_usd == pytest.approx(0.10)  # clamped by replicate_max_usd_per_job


def test_estimate_missing_pricing_returns_null_with_reason():
    # OpenRouter script + fal.ai media + deepgram TTS: none have unit pricing configured in Settings.
    settings = _settings(
        script_provider="openrouter",
        openrouter_api_key="sk-or-test",
        media_provider="fal",
        fal_api_key="fal-test",
        fal_max_usd_per_job=0.35,
        tts_provider="deepgram",
        deepgram_api_key="dg-test",
    )
    est = estimate_job_plan(
        topic="How rainbows form",
        template="bold",
        script=None,
        voice=None,
        speed=None,
        visuals="ai",
        source_upload_id=None,
        voiceover_upload_id=None,
        captions=None,
        caption_style=None,
        settings=settings,
        plan=PLANS["pro"],
        usage=_usage(),
        now=NOW,
        anchor_day=1,
    )
    assert est.cost.estimated_usd is None
    assert est.cost.reason is not None
    assert "script" in est.cost.reason and "media" in est.cost.reason and "tts" in est.cost.reason
    assert est.cost.breakdown["media"].estimated_usd is None
    assert est.cost.breakdown["media"].max_usd == pytest.approx(0.35)
    assert est.cost.breakdown["tts"].estimated_usd is None
    assert est.cost.breakdown["script"].estimated_usd is None


def test_estimate_director_pipeline_reports_cap_and_null_estimate():
    settings = _settings(
        pipeline="director",
        script_provider="openrouter",
        openrouter_api_key="sk-or-test",
        director_max_usd_per_job=1.25,
        tts_provider="kokoro",
    )
    est = estimate_job_plan(
        topic="How glaciers carve valleys",
        template="bold",
        script=None,
        voice=None,
        speed=None,
        visuals="stock",
        source_upload_id=None,
        voiceover_upload_id=None,
        captions=None,
        caption_style=None,
        settings=settings,
        plan=PLANS["business"],
        usage=_usage(),
        now=NOW,
        anchor_day=1,
    )
    assert est.resolved["pipeline"] == "director"
    assert est.cost.estimated_usd is None
    assert est.cost.max_usd == pytest.approx(1.25)
    assert est.cost.breakdown["director"].max_usd == pytest.approx(1.25)
    assert est.cost.reason and "VS_DIRECTOR_MAX_USD_PER_JOB" in est.cost.reason


def test_estimate_quota_denial_for_concurrency_and_budget():
    settings = _settings(script_provider="deterministic", media_provider="procedural", tts_provider="espeak")
    at_conc = estimate_job_plan(
        topic="How clouds form",
        template="bold",
        script=None,
        voice=None,
        speed=None,
        visuals=None,
        source_upload_id=None,
        voiceover_upload_id=None,
        captions=None,
        caption_style=None,
        settings=settings,
        plan=PLANS["free"],
        usage=_usage(running=1),
        now=NOW,
        anchor_day=1,
    )
    assert at_conc.quota.allowed is False
    assert at_conc.quota.reason == "concurrency limit reached"
    assert at_conc.quota.retry_after_s == 30

    over_budget = estimate_job_plan(
        topic="How clouds form",
        template="bold",
        script=None,
        voice=None,
        speed=None,
        visuals=None,
        source_upload_id=None,
        voiceover_upload_id=None,
        captions=None,
        caption_style=None,
        settings=settings,
        plan=PLANS["free"],
        usage=_usage(used=295),
        now=NOW,
        anchor_day=1,
    )
    assert over_budget.quota.allowed is False
    assert over_budget.quota.reason == "monthly render quota exceeded"
    assert over_budget.quota.retry_after_s and over_budget.quota.retry_after_s > 0


def test_estimate_route_via_fastapi_testclient(monkeypatch):
    """Exercise the FastAPI POST /v1/jobs/estimate route directly without requiring Postgres."""
    import types
    import uuid

    from fastapi.testclient import TestClient

    from video_studio import api as api_mod
    from video_studio.db import get_session

    tenant_id = uuid.uuid4()
    fake_tenant = types.SimpleNamespace(id=tenant_id, name="t1", plan="free", created_at=NOW)

    class _FakeDB:
        def get(self, model, pk):
            return fake_tenant

        def execute(self, *a, **kw):
            raise AssertionError("unexpected DB write/query")

    # 1. Missing bearer token -> 401 (with dummy session override so no Postgres needed).
    api_mod.app.dependency_overrides[get_session] = lambda: _FakeDB()
    try:
        with TestClient(api_mod.app) as tc:
            assert tc.post("/v1/jobs/estimate", json={"topic": "How tides work"}).status_code == 401

        # 2. Authenticated requests -> 200 dry-run estimate, 422 on invalid body.
        api_mod.app.dependency_overrides[api_mod.current_tenant] = lambda: tenant_id
        monkeypatch.setattr("video_studio.usage.current_usage", lambda db, t, now, **kw: _usage(used=30, running=0))
        monkeypatch.setattr(api_mod, "get_settings", lambda: _settings())

        with TestClient(api_mod.app) as tc:
            r = tc.post("/v1/jobs/estimate", json={"topic": "How tides work", "template": "bold"})
            assert r.status_code == 200, r.text
            data = r.json()
            assert data["resolved"]["template"] == "bold"
            assert data["quota"]["allowed"] is True
            assert data["quota"]["render_seconds_used"] == 30
            assert data["quota"]["render_seconds_remaining"] == 270
            assert data["cost"]["estimated_usd"] == 0.0
            assert data["duration"]["expected_seconds"] > 0

            bad = tc.post("/v1/jobs/estimate", json={"topic": "x"})
            assert bad.status_code == 422
    finally:
        api_mod.app.dependency_overrides.clear()


@pytest.mark.db
def test_estimate_endpoint_is_dry_run_and_tenant_isolated(client, make_tenant, monkeypatch):
    monkeypatch.setattr("video_studio.api.get_settings", lambda: _settings())
    _, h1 = make_tenant("est-t1", plan="free")
    _, h2 = make_tenant("est-t2", plan="pro")

    # Unauthenticated is 401.
    assert client.post("/v1/jobs/estimate", json={"topic": "How tides work"}).status_code == 401

    # Create a preset for tenant 1, estimate with it, verify no job is created.
    preset = client.post(
        "/v1/presets",
        json={"kind": "preset", "name": "Fast Stock", "config": {"template": "minimal", "visuals": "stock"}},
        headers=h1,
    ).json()

    r = client.post(
        "/v1/jobs/estimate",
        json={"topic": "How tides work", "preset_id": preset["id"]},
        headers=h1,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["resolved"]["template"] == "minimal"
    assert body["resolved"]["preset"]["id"] == preset["id"]
    assert body["quota"]["allowed"] is True
    assert body["cost"]["estimated_usd"] == 0.0
    assert body["duration"]["expected_seconds"] > 0

    # Dry-run: zero jobs were created.
    assert client.get("/v1/jobs", headers=h1).json() == []

    # Tenant 2 cannot use tenant 1's preset -> 404.
    other = client.post(
        "/v1/jobs/estimate",
        json={"topic": "How tides work", "preset_id": preset["id"]},
        headers=h2,
    )
    assert other.status_code == 404


def test_r3_f12_supplied_script_is_priced_and_pending_script_stays_unknown():
    """Round 3 Finding #12: supplied script computes exact TTS cost from spoken lines; topic-only stays unknown."""
    from video_studio.script_text import parse_script

    cfg = _settings(tts_provider="openai", openai_api_key="fixture", openai_tts_model="tts-1-hd")
    script = "The river flows from the mountains. It supplies water for the valley."
    expected_chars = len("".join(parse_script(script).sentences))
    expected_usd = round(expected_chars * 0.00003, 6)

    known = estimate_job_plan(
        topic="Local geography",
        template="bold",
        script=script,
        voice="openai:echo",
        speed=1.0,
        visuals="stock",
        source_upload_id=None,
        voiceover_upload_id=None,
        captions=None,
        caption_style=None,
        settings=cfg,
        plan=PLANS["pro"],
        usage=_usage(),
        now=NOW,
        anchor_day=1,
    )
    assert known.cost.breakdown["tts"].provider == "openai"
    assert known.cost.breakdown["tts"].estimated_usd == pytest.approx(expected_usd)
    assert known.cost.breakdown["tts"].max_usd == pytest.approx(expected_usd)
    assert known.cost.estimated_usd == pytest.approx(expected_usd)

    pending = estimate_job_plan(
        topic="Local geography",
        template="bold",
        script=None,
        voice="openai:echo",
        speed=1.0,
        visuals="stock",
        source_upload_id=None,
        voiceover_upload_id=None,
        captions=None,
        caption_style=None,
        settings=cfg,
        plan=PLANS["pro"],
        usage=_usage(),
        now=NOW,
        anchor_day=1,
    )
    assert pending.cost.breakdown["tts"].provider == "openai"
    assert pending.cost.breakdown["tts"].estimated_usd is None
    assert pending.cost.breakdown["tts"].max_usd is None
    assert "unknown" in (pending.cost.breakdown["tts"].reason or "").lower()


@pytest.mark.db
def test_r3_f5_owned_paid_clone_estimate_matches_worker_not_espeak_free(client, make_tenant, monkeypatch, tmp_path):
    """Round 3 Finding #5: an owned ElevenLabs clone on an espeak server never estimates $0 and matches the worker."""
    import uuid

    from tests.test_voice_cloning_and_replicate_whisper import _audible_wav, _upload_ready_audio
    from video_studio import voice_cloning
    from video_studio.config import get_settings
    from video_studio.jobs import _job_providers
    from video_studio.script_text import parse_script

    tenant_id, owner = make_tenant()
    cfg = get_settings().model_copy(
        update={
            "pipeline": "legacy",
            "tts_provider": "espeak",
            "elevenlabs_api_key": "fixture",
            "elevenlabs_voice_id": "",
        }
    )
    monkeypatch.setattr("video_studio.voice_cloning_api.get_settings", lambda: cfg)
    monkeypatch.setattr("video_studio.api.get_settings", lambda: cfg)
    monkeypatch.setattr("video_studio.worker.enqueue", lambda *a, **kw: None)

    sample = _upload_ready_audio(client, owner, _audible_wav(tmp_path / "sample.wav", duration_s=3.5))
    spoken = _upload_ready_audio(client, owner, _audible_wav(tmp_path / "spoken.wav", duration_s=2.5))
    phrase = client.get(
        "/v1/voice-studio/consent-phrase",
        params={"speaker_name": "Jane Owner", "external_provider": "elevenlabs"},
        headers=owner,
    ).json()

    calls: list[str] = []

    def _mock_clone(*_a, **_k):
        calls.append("clone")
        return {"provider": "elevenlabs", "voice_id": "mockJane", "remote_managed": True}

    monkeypatch.setattr(voice_cloning, "clone_voice_on_provider", _mock_clone)
    monkeypatch.setattr(
        "video_studio.providers.elevenlabs_tts.ElevenLabsTTS.synthesize",
        lambda self, text, path: (calls.append("elevenlabs"), _audible_wav(path))[1],
    )

    row = client.post(
        "/v1/voice-studio/voices/clone",
        headers=owner,
        json={
            "name": "Jane Project Voice",
            "external_provider": "elevenlabs",
            "sample_upload_id": sample,
            "consent_attestation": {
                "speaker_name": "Jane Owner",
                "rights_holder": "Jane Owner",
                "statement": "I authorize voice cloning for my project.",
                "is_account_holder": True,
                "attested": True,
                "consent_phrase_id": phrase["phrase_id"],
                "recorded_transcript": phrase["phrase_text"],
                "consent_recording_upload_id": spoken,
            },
        },
    )
    assert row.status_code == 201, row.text
    vid = f"custom:{row.json()['id']}"

    # 1. Pending topic job: must report elevenlabs with unknown (None) cost, NEVER $0 / espeak!
    topic_payload = {"voice": vid, "topic": "Spring flowers and water"}
    est_topic = client.post("/v1/jobs/estimate", headers=owner, json=topic_payload)
    assert est_topic.status_code == 200, est_topic.text
    tts_topic = est_topic.json()["cost"]["breakdown"]["tts"]
    assert tts_topic["provider"] == "elevenlabs"
    assert tts_topic["estimated_usd"] is None
    assert tts_topic["max_usd"] is None
    assert est_topic.json()["cost"]["estimated_usd"] is None

    # 2. Supplied script job: must report exact ElevenLabs cost from spoken characters.
    script = "These plants need water every morning."
    expected_usd = round(len("".join(parse_script(script).sentences)) * 0.0003, 6)
    est_script = client.post(
        "/v1/jobs/estimate",
        headers=owner,
        json={"topic": "Spring flowers", "voice": vid, "script": script},
    )
    assert est_script.status_code == 200, est_script.text
    tts_script = est_script.json()["cost"]["breakdown"]["tts"]
    assert tts_script["provider"] == "elevenlabs"
    assert tts_script["estimated_usd"] == pytest.approx(expected_usd)
    assert tts_script["max_usd"] == pytest.approx(expected_usd)

    # 3. Worker actually dispatches to ElevenLabs (matching the estimator).
    providers = _job_providers(cfg, None, uuid.UUID(tenant_id), topic_payload)
    providers.tts.synthesize("These plants need water.", tmp_path / "check.wav")
    assert calls == ["clone", "elevenlabs", "elevenlabs"]
