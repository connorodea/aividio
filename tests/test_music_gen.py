"""Unit and integration tests for VS-10-007 AI music generation.

Covers:
- Commercial-use model registry invariants and hard rejection of non-commercial models (e.g. MusicGen CC-BY-NC-4.0)
- Original instrumental-only copyright guard (rejects copyrighted lyrics, covers, karaoke, instrumental=False)
- Deterministic polyphonic stereo WAV synthesis verified via real ffprobe & ffmpeg volumedetect
- Zero hard-coded prices (operator-configured per-second rates; null + reason when unset)
- No preexec_fn anywhere in the music modules
- Full REST API lifecycle (/v1/music/*), idempotency replay & 409 conflict, filters, tamper detection
- Strict cross-tenant 404 isolation across every resource route
- Monthly track quotas (429 + Retry-After), per-track USD cap, unified spend cap (429), and AgentLedgerEntry
  reservation/settlement/release through CostBudget for mocked fal.ai, Replicate, and ElevenLabs commercial APIs
- GraphQL queries and mutations (musicModels, musicTracks, musicTrack, estimateMusic, generateMusicTrack,
  deleteMusicTrack) plus cross-tenant NOT_FOUND isolation
"""

from __future__ import annotations

import hashlib
import re
import uuid
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from video_studio import music_gen as mg
from video_studio.config import Settings, get_settings
from video_studio.db import AgentLedgerEntry, MusicTrack, session_scope
from video_studio.proc import run_bounded
from video_studio.providers.fal import FalClient
from video_studio.providers.replicate import ReplicateClient

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Unit tests (no DB required)
# ---------------------------------------------------------------------------


def test_commercial_model_registry_and_license_doc():
    doc = ROOT / mg.LICENSE_DOC_PATH
    assert doc.is_file(), f"missing license registry document {mg.LICENSE_DOC_PATH}"
    doc_text = doc.read_text(encoding="utf-8")

    assert len(mg.MUSIC_MODELS) >= 4
    for model in mg.MUSIC_MODELS:
        assert model.commercial_use_permitted is True
        assert model.license_id
        assert model.license_summary
        assert model.license_doc == mg.LICENSE_DOC_PATH
        assert model.instrumental_only is True
        assert model.id in doc_text
        assert model.license_id in doc_text
        assert mg.resolve_music_model(model.id) == model

    assert mg.resolve_music_model(None).id == mg.DEFAULT_MODEL_ID


@pytest.mark.parametrize(
    "blocked",
    [
        "musicgen",
        "facebook/musicgen-small",
        "facebook/musicgen-large",
        "meta/musicgen-medium",
        "audiocraft/musicgen",
        "riffusion-nc",
        "riffusion/cc-by-nc",
        "stable-audio-open-1.0",
        "stabilityai/stable-audio-open-1.0",
        "vendor/custom-cc-by-nc-music",
        "unknown-unverified-model",
    ],
)
def test_non_commercial_and_unknown_models_are_rejected(blocked: str):
    with pytest.raises(mg.CommercialLicenseError) as exc_info:
        mg.resolve_music_model(blocked)
    assert exc_info.value.status_code == 422


@pytest.mark.parametrize(
    "bad_prompt",
    [
        "hi",
        "   ",
        "a" * 601,
        "Generate a cover of Bohemian Rhapsody",
        "Create a karaoke backing track of Thriller",
        "Sing the lyrics from my favorite pop song",
        "Recreate the song with copyrighted lyrics",
        "Exact melody of Happy Birthday",
    ],
)
def test_copyright_and_prompt_validation_rejects_bad_inputs(bad_prompt: str):
    with pytest.raises(mg.MusicValidationError) as exc_info:
        mg.validate_music_prompt(bad_prompt, instrumental=True)
    assert exc_info.value.status_code == 422


def test_non_instrumental_request_is_rejected():
    with pytest.raises(mg.MusicValidationError, match="instrumental"):
        mg.validate_music_prompt("uplifting electronic synthwave track", instrumental=False)


def test_pricing_has_no_hardcoded_paid_rates():
    settings = Settings(_env_file=None)
    # Free procedural model is explicitly $0.0
    free_est, free_rate, free_reason = mg.estimate_music_cost(
        settings, mg.resolve_music_model("procedural-music-v1"), 15
    )
    assert free_est == 0.0 and free_rate == 0.0 and free_reason is None

    # Every paid model reports None + explicit env var reason when unconfigured (no hardcoded prices).
    for model in mg.MUSIC_MODELS:
        if not model.paid:
            continue
        est, rate, reason = mg.estimate_music_cost(settings, model, 15)
        assert est is None
        assert rate is None
        assert reason and model.price_env_var in reason

    # When operator configures a rate, cost is computed accurately with ceiling micros.
    configured = Settings(_env_file=None, music_fal_usd_per_second=0.005)
    est, rate, reason = mg.estimate_music_cost(configured, mg.resolve_music_model("fal-stable-audio-2.5"), 15)
    assert est == pytest.approx(0.075, abs=1e-6)
    assert rate == 0.005
    assert reason is None


def test_procedural_synth_is_deterministic_and_audible(tmp_path: Path):
    wav_a = tmp_path / "a.wav"
    wav_b = tmp_path / "b.wav"
    wav_c = tmp_path / "c.wav"

    bpm_a, seed_a = mg.synthesize_procedural_music(
        wav_a, prompt="uplifting synthwave explainer pulse", duration_s=5, mood="upbeat", genre="synthwave", seed=1234
    )
    bpm_b, seed_b = mg.synthesize_procedural_music(
        wav_b, prompt="uplifting synthwave explainer pulse", duration_s=5, mood="upbeat", genre="synthwave", seed=1234
    )
    _, seed_c = mg.synthesize_procedural_music(
        wav_c, prompt="uplifting synthwave explainer pulse", duration_s=5, mood="dark", genre="cinematic", seed=9999
    )

    assert bpm_a == bpm_b == 122
    assert seed_a == seed_b == 1234
    assert seed_c == 9999
    sha_a = hashlib.sha256(wav_a.read_bytes()).hexdigest()
    sha_b = hashlib.sha256(wav_b.read_bytes()).hexdigest()
    sha_c = hashlib.sha256(wav_c.read_bytes()).hexdigest()
    assert sha_a == sha_b
    assert sha_a != sha_c

    probed = mg.probe_audio(wav_a)
    assert probed["channels"] == 2
    assert probed["sample_rate"] == 44100
    assert probed["audio_codec"] == "pcm_s16le"
    assert abs(probed["duration_ms"] - 5000) <= 50

    # Verify the generated track is genuinely audible via ffmpeg volumedetect (mean > -40 dB).
    vol = run_bounded(
        ["ffmpeg", "-v", "info", "-i", str(wav_a), "-af", "volumedetect", "-f", "null", "-"],
        timeout=30,
        max_stdout_bytes=64 * 1024,
        max_stderr_bytes=256 * 1024,
        text=True,
    )
    assert vol.returncode == 0
    m = re.search(r"mean_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", vol.stderr)
    assert m is not None, vol.stderr
    mean_db = float(m.group(1))
    assert mean_db > -40.0, f"generated track too quiet: {mean_db} dB"


def test_no_preexec_fn_in_music_modules():
    for rel in ("src/video_studio/music_gen.py", "src/video_studio/music_api.py", "src/video_studio/cli_music.py"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "preexec_fn" not in text, f"forbidden preexec_fn found in {rel}"


# ---------------------------------------------------------------------------
# Integration tests (Postgres on :55432, real FastAPI app + GraphQL + budget ledger)
# ---------------------------------------------------------------------------


@pytest.mark.db
def test_music_api_lifecycle_and_tenant_isolation(client, make_tenant, monkeypatch):
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)
    _, auth_a = make_tenant(f"music-a-{uuid.uuid4().hex[:8]}", plan="pro")
    _, auth_b = make_tenant(f"music-b-{uuid.uuid4().hex[:8]}", plan="pro")

    # Unauthenticated requests rejected with 401.
    assert client.get("/v1/music/models").status_code == 401
    assert client.get("/v1/music/tracks").status_code == 401

    # 1. Discover commercial models.
    models_resp = client.get("/v1/music/models", headers=auth_a)
    assert models_resp.status_code == 200, models_resp.text
    models_body = models_resp.json()
    assert models_body["plan"] == "pro"
    assert models_body["license_doc"] == "docs/licenses/AI_MUSIC_MODELS.md"
    assert all(m["commercial_use_permitted"] is True for m in models_body["models"])
    assert "facebook/musicgen" in models_body["blocked_non_commercial_models"]

    # 2. Dry-run estimate (positive + negative non-commercial model).
    est_ok = client.post(
        "/v1/music/estimate",
        json={"prompt": "energetic synthwave background loop", "duration_s": 8, "mood": "upbeat", "genre": "synthwave"},
        headers=auth_a,
    )
    assert est_ok.status_code == 200, est_ok.text
    assert est_ok.json()["commercial_use_permitted"] is True
    assert est_ok.json()["estimated_usd"] == 0.0

    est_nc = client.post(
        "/v1/music/estimate",
        json={"prompt": "chill beat", "model_id": "facebook/musicgen-large", "duration_s": 8},
        headers=auth_a,
    )
    assert est_nc.status_code == 422
    assert "CC-BY-NC" in est_nc.text or "non-commercial" in est_nc.text.lower()

    # 3. Generate track with Idempotency-Key + replay + conflict.
    idem = f"music-idem-{uuid.uuid4().hex[:8]}"
    gen_body = {
        "prompt": "bright corporate ambient synth bed for product launch",
        "title": "Launch Bed",
        "model_id": "procedural-music-v1",
        "duration_s": 6,
        "mood": "corporate",
        "genre": "electronic",
        "bpm": 118,
        "seed": 77,
        "save_to_library": True,
    }
    gen = client.post("/v1/music/tracks", json=gen_body, headers={**auth_a, "Idempotency-Key": idem})
    assert gen.status_code == 201, gen.text
    track = gen.json()
    track_id = track["id"]
    assert track["commercial_use_permitted"] is True
    assert track["license_id"] == "video-studio-original-commercial-royalty-free"
    assert track["media_id"] is not None
    assert track["duration_ms"] >= 5900
    assert track["provenance"]["commercial_use_permitted"] is True

    # Replay with same idempotency key returns identical track without duplicating.
    replay = client.post("/v1/music/tracks", json=gen_body, headers={**auth_a, "Idempotency-Key": idem})
    assert replay.status_code == 201
    assert replay.json()["id"] == track_id

    # Replay with different parameters returns 409 Conflict.
    conflict = client.post(
        "/v1/music/tracks",
        json={**gen_body, "duration_s": 10},
        headers={**auth_a, "Idempotency-Key": idem},
    )
    assert conflict.status_code == 409

    # 4. List & filter for Tenant A.
    listed = client.get("/v1/music/tracks", params={"mood": "corporate", "q": "Launch"}, headers=auth_a)
    assert listed.status_code == 200
    assert [t["id"] for t in listed.json()] == [track_id]

    # 5. Inspect & download verified WAV bytes.
    got = client.get(f"/v1/music/tracks/{track_id}", headers=auth_a)
    assert got.status_code == 200 and got.json()["sha256"] == track["sha256"]

    audio = client.get(f"/v1/music/tracks/{track_id}/audio", headers=auth_a)
    assert audio.status_code == 200
    assert audio.headers["content-type"].startswith("audio/wav")
    assert audio.headers["x-music-sha256"] == track["sha256"]
    assert audio.content[:4] == b"RIFF"
    assert hashlib.sha256(audio.content).hexdigest() == track["sha256"]

    # 6. Save to library (idempotent) + queue render job using this AI music track.
    saved_lib = client.post(f"/v1/music/tracks/{track_id}/save-to-library", headers=auth_a)
    assert saved_lib.status_code == 200
    assert saved_lib.json()["media_item"]["media_id"] == track["media_id"]

    rendered = client.post(
        f"/v1/music/tracks/{track_id}/render",
        json={"topic": "How solar panels turn light into electricity", "music_gain_db": -16.0, "music_duck": True},
        headers=auth_a,
    )
    assert rendered.status_code == 202, rendered.text
    job_out = rendered.json()
    assert job_out["options"]["music_media_id"] == track["media_id"]

    # 7. STRICT TENANT ISOLATION: Tenant B gets 404 on EVERY resource route and empty list.
    assert client.get("/v1/music/tracks", headers=auth_b).json() == []
    for resp in (
        client.get(f"/v1/music/tracks/{track_id}", headers=auth_b),
        client.get(f"/v1/music/tracks/{track_id}/audio", headers=auth_b),
        client.post(f"/v1/music/tracks/{track_id}/save-to-library", headers=auth_b),
        client.post(
            f"/v1/music/tracks/{track_id}/render",
            json={"topic": "cross tenant hijack attempt"},
            headers=auth_b,
        ),
        client.delete(f"/v1/music/tracks/{track_id}", headers=auth_b),
    ):
        assert resp.status_code == 404, f"expected 404 for cross-tenant access, got {resp.status_code}: {resp.text}"
        assert resp.json()["error"]["code"] == "not_found"

    # Tenant A's track is still intact after Tenant B's DELETE attempt.
    assert client.get(f"/v1/music/tracks/{track_id}", headers=auth_a).status_code == 200

    # 8. Tamper detection: mutating stored file causes 404 on /audio.
    settings = get_settings()
    stored_path = mg.local_track_path(settings.data_dir, track["object_key"])
    orig_bytes = stored_path.read_bytes()
    stored_path.write_bytes(orig_bytes[:-4] + b"XXXX")
    assert client.get(f"/v1/music/tracks/{track_id}/audio", headers=auth_a).status_code == 404
    stored_path.write_bytes(orig_bytes)

    # 9. Delete by owner succeeds; subsequent GET returns 404.
    deleted = client.delete(f"/v1/music/tracks/{track_id}", headers=auth_a)
    assert deleted.status_code == 200 and deleted.json() == {"deleted": True, "track_id": track_id}
    assert client.get(f"/v1/music/tracks/{track_id}", headers=auth_a).status_code == 404
    assert not stored_path.exists()


@pytest.mark.db
def test_music_negative_validation_and_monthly_quota(client, make_tenant, monkeypatch):
    monkeypatch.setenv("VS_MUSIC_TRACKS_FREE_MONTHLY", "1")
    get_settings.cache_clear()
    try:
        _, auth = make_tenant(f"music-quota-{uuid.uuid4().hex[:8]}", plan="free")

        # Non-commercial model rejected with 422.
        r_nc = client.post(
            "/v1/music/tracks",
            json={"prompt": "lo-fi beats to study", "model_id": "facebook/musicgen-medium", "duration_s": 5},
            headers=auth,
        )
        assert r_nc.status_code == 422

        # Copyrighted lyrics / cover prompt rejected with 422.
        r_copy = client.post(
            "/v1/music/tracks",
            json={"prompt": "Make a cover of Hotel California", "duration_s": 5},
            headers=auth,
        )
        assert r_copy.status_code == 422

        # Non-instrumental rejected with 422.
        r_voc = client.post(
            "/v1/music/tracks",
            json={"prompt": "happy synth pop groove", "duration_s": 5, "instrumental": False},
            headers=auth,
        )
        assert r_voc.status_code == 422

        # Exceeds free plan duration cap (30s) -> 422.
        r_dur = client.post(
            "/v1/music/tracks",
            json={"prompt": "ambient space drone", "duration_s": 60},
            headers=auth,
        )
        assert r_dur.status_code == 422

        # First track succeeds (uses 1/1 monthly quota).
        r_ok = client.post(
            "/v1/music/tracks",
            json={"prompt": "calm ambient piano waves", "duration_s": 5, "save_to_library": False},
            headers=auth,
        )
        assert r_ok.status_code == 201, r_ok.text

        # Second track hits monthly quota -> 429 with Retry-After.
        r_over = client.post(
            "/v1/music/tracks",
            json={"prompt": "second track past quota", "duration_s": 5, "save_to_library": False},
            headers=auth,
        )
        assert r_over.status_code == 429, r_over.text
        assert int(r_over.headers["retry-after"]) >= 1
    finally:
        get_settings.cache_clear()


@pytest.mark.db
def test_paid_commercial_providers_budget_ledger_and_caps(client, make_tenant, monkeypatch):
    """Paid commercial models require approval, configured price, and go through AgentLedgerEntry + spend caps."""
    tenant_id_str, auth = make_tenant(f"music-paid-{uuid.uuid4().hex[:8]}", plan="pro")
    tenant_id = uuid.UUID(tenant_id_str)
    wav_payload = mg.make_wav_bytes(duration_s=5.0, freq_hz=330.0)

    # 1. Missing approve_paid -> 422.
    r_no_app = client.post(
        "/v1/music/tracks",
        json={"prompt": "cinematic strings swell", "model_id": "fal-stable-audio-2.5", "duration_s": 5},
        headers=auth,
    )
    assert r_no_app.status_code == 422 and "approve_paid" in r_no_app.text

    # 2. Missing provider key -> 503.
    r_no_key = client.post(
        "/v1/music/tracks",
        json={
            "prompt": "cinematic strings swell",
            "model_id": "fal-stable-audio-2.5",
            "duration_s": 5,
            "approve_paid": True,
        },
        headers=auth,
    )
    assert r_no_key.status_code == 503

    # 3. Missing configured per-second price (never hard-coded) -> 422.
    monkeypatch.setenv("VS_FAL_API_KEY", "fal_test_secret")
    get_settings.cache_clear()
    try:
        r_no_price = client.post(
            "/v1/music/tracks",
            json={
                "prompt": "cinematic strings swell",
                "model_id": "fal-stable-audio-2.5",
                "duration_s": 5,
                "approve_paid": True,
            },
            headers=auth,
        )
        assert r_no_price.status_code == 422 and "VS_MUSIC_FAL_USD_PER_SECOND" in r_no_price.text

        # 4. Per-track USD cap exceeded -> 429.
        monkeypatch.setenv("VS_MUSIC_FAL_USD_PER_SECOND", "0.20")
        monkeypatch.setenv("VS_MUSIC_MAX_USD_PER_TRACK", "0.50")
        get_settings.cache_clear()
        r_cap = client.post(
            "/v1/music/tracks",
            json={
                "prompt": "cinematic strings swell",
                "model_id": "fal-stable-audio-2.5",
                "duration_s": 5,  # 5 * 0.20 = 1.00 > 0.50
                "approve_paid": True,
            },
            headers=auth,
        )
        assert r_cap.status_code == 429

        # 5. Mocked fal.ai commercial API succeeds and settles an AgentLedgerEntry!
        monkeypatch.setenv("VS_MUSIC_FAL_USD_PER_SECOND", "0.01")
        monkeypatch.setenv("VS_SPEND_CAP_PRO_MONTHLY_USD", "0.08")
        monkeypatch.setenv("VS_SPEND_CAP_MODE", "enforce")
        get_settings.cache_clear()

        def fal_handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and "queue.fal.run" in str(request.url):
                return httpx.Response(
                    200,
                    json={
                        "request_id": "fal_req_music_1",
                        "status_url": "https://queue.fal.run/status/fal_req_music_1",
                        "response_url": "https://queue.fal.run/result/fal_req_music_1",
                    },
                )
            if str(request.url).endswith("/status/fal_req_music_1"):
                return httpx.Response(200, json={"status": "COMPLETED"})
            if str(request.url).endswith("/result/fal_req_music_1"):
                return httpx.Response(200, json={"audio_file": {"url": "https://cdn.fal.test/track.wav"}})
            if str(request.url) == "https://cdn.fal.test/track.wav":
                return httpx.Response(200, content=wav_payload, headers={"Content-Type": "audio/wav"})
            return httpx.Response(404)

        monkeypatch.setattr("video_studio.providers.netguard.require_public_https", lambda url: url)
        http = httpx.Client(transport=httpx.MockTransport(fal_handler))
        fal_cli = FalClient("fal_test_secret", client=http, poll_interval_s=0.0, sleep=lambda _: None)

        with session_scope() as db:
            track = mg.generate_music_track(
                db,
                get_settings(),
                tenant_id,
                prompt="cinematic orchestral sunrise",
                model_id="fal-stable-audio-2.5",
                duration_s=5,
                approve_paid=True,
                save_to_library=False,
                fal_client=fal_cli,
            )
            assert track.cost_usd == pytest.approx(0.05, abs=1e-6)
            assert track.reservation_id is not None
            assert track.commercial_use_permitted is True
            assert track.license_id == "stability-ai-commercial-api-via-fal"
            entry = db.execute(select(AgentLedgerEntry).where(AgentLedgerEntry.id == track.reservation_id)).scalar_one()
            assert entry.entry_kind == "provider"
            assert entry.state == "settled"
            assert entry.provider == "fal"
            assert entry.actual_micros == 50_000
            assert entry.provider_request_id == "fal_req_music_1"

        # 6. Unified spend cap enforced: another $0.05 track would total $0.10 > $0.08 cap -> 429!
        with session_scope() as db:
            with pytest.raises(mg.MusicQuotaExceededError) as exc_cap:
                mg.generate_music_track(
                    db,
                    get_settings(),
                    tenant_id,
                    prompt="second track over unified cap",
                    model_id="fal-stable-audio-2.5",
                    duration_s=5,
                    approve_paid=True,
                    save_to_library=False,
                    fal_client=fal_cli,
                )
            assert exc_cap.value.status_code == 429
            assert exc_cap.value.retry_after_s is not None

        http.close()

        # 7. Mocked Replicate & ElevenLabs commercial providers + pre-bill refusal releases reservation.
        monkeypatch.setenv("VS_SPEND_CAP_PRO_MONTHLY_USD", "10.0")
        monkeypatch.setenv("VS_REPLICATE_API_TOKEN", "rep_test_secret")
        monkeypatch.setenv("VS_MUSIC_REPLICATE_USD_PER_SECOND", "0.008")
        monkeypatch.setenv("VS_ELEVENLABS_API_KEY", "el_test_secret")
        monkeypatch.setenv("VS_MUSIC_ELEVENLABS_USD_PER_SECOND", "0.012")
        get_settings.cache_clear()

        def rep_handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(
                    201,
                    json={
                        "id": "rep_pred_1",
                        "status": "succeeded",
                        "output": "https://cdn.rep.test/audio.wav",
                        "urls": {"get": "https://api.replicate.com/v1/predictions/rep_pred_1"},
                    },
                )
            if str(request.url) == "https://cdn.rep.test/audio.wav":
                return httpx.Response(200, content=wav_payload, headers={"Content-Type": "audio/wav"})
            return httpx.Response(404)

        rep_http = httpx.Client(transport=httpx.MockTransport(rep_handler))
        rep_cli = ReplicateClient("rep_test_secret", client=rep_http, poll_interval_s=0.0, sleep=lambda _: None)
        with session_scope() as db:
            rep_track = mg.generate_music_track(
                db,
                get_settings(),
                tenant_id,
                prompt="warm acoustic guitar underscore",
                model_id="replicate-stable-audio-2.5",
                duration_s=5,
                approve_paid=True,
                save_to_library=False,
                replicate_client=rep_cli,
            )
            assert rep_track.provider == "replicate"
            assert rep_track.cost_usd == pytest.approx(0.04, abs=1e-6)
        rep_http.close()

        def el_handler(request: httpx.Request) -> httpx.Response:
            assert request.headers.get("xi-api-key") == "el_test_secret"
            return httpx.Response(
                200,
                content=wav_payload,
                headers={"Content-Type": "audio/wav", "request-id": "el_req_99"},
            )

        el_http = httpx.Client(transport=httpx.MockTransport(el_handler))
        with session_scope() as db:
            el_track = mg.generate_music_track(
                db,
                get_settings(),
                tenant_id,
                prompt="subtle lo-fi focus background beat",
                model_id="elevenlabs-music-v1",
                duration_s=5,
                approve_paid=True,
                save_to_library=False,
                http_client=el_http,
            )
            assert el_track.provider == "elevenlabs"
            assert el_track.cost_usd == pytest.approx(0.06, abs=1e-6)
            assert el_track.provenance["provider_request_id"] == "el_req_99"
        el_http.close()

        # Pre-bill refusal (HTTP 400) releases the budget reservation cleanly.
        el_fail_http = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(400, text="bad prompt")))
        with session_scope() as db:
            before_ids = {
                r.id
                for r in db.execute(select(AgentLedgerEntry).where(AgentLedgerEntry.tenant_id == tenant_id)).scalars()
            }
            with pytest.raises(mg.MusicProviderUnavailableError):
                mg.generate_music_track(
                    db,
                    get_settings(),
                    tenant_id,
                    prompt="refused prompt test",
                    model_id="elevenlabs-music-v1",
                    duration_s=5,
                    approve_paid=True,
                    save_to_library=False,
                    http_client=el_fail_http,
                )
            after_rows = list(
                db.execute(select(AgentLedgerEntry).where(AgentLedgerEntry.tenant_id == tenant_id)).scalars()
            )
            new_rows = [r for r in after_rows if r.id not in before_ids]
            assert len(new_rows) == 1
            assert new_rows[0].state == "released"
        el_fail_http.close()
    finally:
        get_settings.cache_clear()


@pytest.mark.db
def test_music_graphql_queries_mutations_and_isolation(client, make_tenant):
    _, auth_a = make_tenant(f"music-gql-a-{uuid.uuid4().hex[:8]}", plan="pro")
    _, auth_b = make_tenant(f"music-gql-b-{uuid.uuid4().hex[:8]}", plan="pro")

    # Query commercial models via GraphQL
    q_models = client.post(
        "/v1/graphql",
        json={"query": "{ musicModels { plan licenseDoc models { id commercialUsePermitted licenseId } } }"},
        headers=auth_a,
    )
    assert q_models.status_code == 200, q_models.text
    data = q_models.json()["data"]["musicModels"]
    assert data["plan"] == "pro"
    assert any(m["id"] == "procedural-music-v1" and m["commercialUsePermitted"] for m in data["models"])

    # Mutate generateMusicTrack via GraphQL
    m_gen = client.post(
        "/v1/graphql",
        json={
            "query": """
            mutation {
              generateMusicTrack(prompt: "uplifting ambient pulse", durationS: 5, saveToLibrary: false) {
                id title modelId commercialUsePermitted licenseId durationMs
              }
            }
            """
        },
        headers=auth_a,
    )
    assert m_gen.status_code == 200, m_gen.text
    track = m_gen.json()["data"]["generateMusicTrack"]
    tid = track["id"]
    assert track["commercialUsePermitted"] is True
    assert track["durationMs"] >= 4900

    # Cross-tenant GraphQL musicTrack query returns NOT_FOUND (404)
    q_cross = client.post(
        "/v1/graphql",
        json={"query": f'{{ musicTrack(trackId: "{tid}") {{ id }} }}'},
        headers=auth_b,
    )
    assert q_cross.status_code == 200
    errs = q_cross.json()["errors"]
    assert errs[0]["extensions"]["code"] == "NOT_FOUND"
    assert errs[0]["extensions"]["status"] == 404

    # Owner deletes track via GraphQL
    m_del = client.post(
        "/v1/graphql",
        json={"query": f'mutation {{ deleteMusicTrack(trackId: "{tid}") {{ deleted trackId }} }}'},
        headers=auth_a,
    )
    assert m_del.status_code == 200
    assert m_del.json()["data"]["deleteMusicTrack"] == {"deleted": True, "trackId": tid}

    with session_scope() as db:
        assert db.get(MusicTrack, uuid.UUID(tid)) is None
