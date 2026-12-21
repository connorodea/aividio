"""Voice picker and per-job speed (VS-07-002): voices catalogue, previews, API options and narration provenance."""

import json
import uuid
import wave
import zipfile
from pathlib import Path
from unittest import mock

import pytest

from video_studio import voices
from video_studio.config import Settings, get_settings
from video_studio.pipeline import Providers, build_providers, run_pipeline, tts_provenance
from video_studio.providers.base import ProviderError
from video_studio.providers.kokoro_proc import KokoroProcessTTS
from video_studio.providers.offline import DeterministicScriptProvider, EspeakTTS, ProceduralMediaProvider

INSTALLED = ["af_heart", "bf_emma", "ff_siwis", "jm_kumo", "zf_xiaobei", "xx_bogus", "af"]


def _voices_file(path: Path, names=INSTALLED) -> Path:
    with zipfile.ZipFile(path, "w") as z:
        for n in names:
            z.writestr(f"{n}.npy", b"\x93NUMPY")
    return path


def _wav(path: Path, ms: int = 400) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(22050)
        w.writeframes(b"\x00\x01" * (22050 * ms // 1000))
    return path


def _kokoro_settings(tmp_path: Path, **kw) -> Settings:
    return Settings(tts_provider="kokoro", kokoro_voices=_voices_file(tmp_path / "voices.bin"), data_dir=tmp_path, **kw)


# --- catalogue --------------------------------------------------------------------------------------------------


def test_voice_id_convention_gives_language_and_gender():
    v = voices.parse_voice_id("bf_emma")
    assert (v.language, v.language_name, v.gender, v.name) == ("en-gb", "British English", "female", "Emma")
    assert voices.parse_voice_id("zm_yunxi").language == "cmn"
    assert voices.parse_voice_id("am_michael").gender == "male"
    for bad in ("xx_bogus", "ax_name", "af", "AF_HEART", "af_heart.npy", "af_he/art"):
        assert voices.parse_voice_id(bad) is None
    assert voices.language_for("ff_siwis") == "fr-fr" and voices.language_for("nope") == "en-us"


def test_installed_reads_the_voices_file_not_a_fixed_list(tmp_path):
    s = _kokoro_settings(tmp_path)
    assert [v.id for v in voices.installed(s)] == ["af_heart", "bf_emma", "ff_siwis", "jm_kumo", "zf_xiaobei"]
    _voices_file(s.kokoro_voices, ["pm_alex"])
    assert [v.id for v in voices.installed(s)] == ["pm_alex"]


def test_installed_is_empty_for_espeak_or_a_missing_file(tmp_path):
    assert voices.installed(Settings(tts_provider="espeak", kokoro_voices=_voices_file(tmp_path / "v.bin"))) == []
    assert voices.installed(Settings(tts_provider="kokoro", kokoro_voices=tmp_path / "missing.bin")) == []


def test_corrupt_voices_file_is_a_provider_error(tmp_path):
    bad = tmp_path / "bad.bin"
    bad.write_bytes(b"not a zip")
    with pytest.raises(ProviderError, match="not a valid archive"):
        voices.installed(Settings(tts_provider="kokoro", kokoro_voices=bad))


def test_check_choice(tmp_path):
    s = _kokoro_settings(tmp_path)
    assert voices.check_choice(s, None) is None and voices.check_choice(s, "bf_emma") is None
    assert "unknown voice" in voices.check_choice(s, "bm_george")
    espeak = Settings(tts_provider="espeak")
    assert voices.check_choice(espeak, None) is None
    assert "kokoro" in voices.check_choice(espeak, "af_heart")


def test_preview_renders_once_then_serves_the_cache(tmp_path):
    s = _kokoro_settings(tmp_path)
    calls = []

    def synth(text, out, voice):
        calls.append((text, voice.id))
        _wav(out)

    v = voices.find(s, "ff_siwis")
    first = voices.preview(s, v, synth)
    again = voices.preview(s, v, synth)
    assert first == again == tmp_path / "voice-previews" / "ff_siwis.wav" and first.stat().st_size > 0
    assert calls == [(voices.PREVIEW_TEXT["fr-fr"], "ff_siwis")]
    assert not [p for p in first.parent.iterdir() if p.name.startswith(".")]


def test_failed_preview_leaves_no_cache_entry(tmp_path):
    s = _kokoro_settings(tmp_path)

    def broken(text, out, voice):
        out.write_bytes(b"partial")
        raise ProviderError("engine died", retryable=True)

    with pytest.raises(ProviderError):
        voices.preview(s, voices.find(s, "af_heart"), broken)
    assert list((tmp_path / "voice-previews").iterdir()) == []


def test_every_language_has_preview_text():
    assert {lang for lang, _ in voices.LANGUAGES.values()} <= set(voices.PREVIEW_TEXT)


# --- providers and provenance -------------------------------------------------------------------------------------


def test_build_providers_applies_the_jobs_voice_speed_and_language(tmp_path):
    s = _kokoro_settings(tmp_path)
    tts = build_providers(s, voice="ff_siwis", speed=1.2).tts
    assert isinstance(tts, KokoroProcessTTS) and (tts.voice, tts.speed, tts.lang) == ("ff_siwis", 1.2, "fr-fr")
    default = build_providers(s).tts
    assert default.voice == s.kokoro_voice and default.speed == round(165 / 165, 3) and default.lang == "en-us"
    assert tts_provenance(tts) == {"engine": "kokoro", "voice": "ff_siwis", "speed": 1.2}


def test_espeak_ignores_voice_but_applies_speed():
    tts = build_providers(Settings(tts_provider="espeak"), voice="bf_emma", speed=1.2).tts
    assert isinstance(tts, EspeakTTS) and tts.wpm == round(172 * 1.2) and tts.voice == "en-us"


def test_kokoro_request_carries_voice_speed_and_lang(tmp_path):
    seen = {}

    def fake_run(cmd, input, **kw):
        seen.update(json.loads(input))
        _wav(Path(seen["out"]))
        return mock.Mock(stdout='{"ok": true}\n', stderr="", returncode=0)

    tts = KokoroProcessTTS(["synth"], tmp_path / "m.onnx", tmp_path / "v.bin", voice="bf_emma", speed=1.2, lang="en-gb")
    with mock.patch("video_studio.providers.kokoro_proc.subprocess.run", fake_run):
        tts.synthesize("Hello there.", tmp_path / "a.wav")
    assert (seen["voice"], seen["speed"], seen["lang"]) == ("bf_emma", 1.2, "en-gb")


class _FakeKokoro:
    name = "kokoro"
    voice = "bm_george"
    speed = 1.2

    def synthesize(self, text, out_path):
        return _wav(Path(out_path), 300 + 10 * len(text))


@pytest.mark.render
def test_narration_provenance_records_voice_and_speed(tmp_path):
    providers = Providers(DeterministicScriptProvider(), ProceduralMediaProvider(), _FakeKokoro())
    run_pipeline("How tides work", tmp_path, providers, Settings())
    narr = json.loads((tmp_path / "narration.json").read_text())
    assert (narr["engine"], narr["voice"], narr["speed"]) == ("kokoro", "bm_george", 1.2)
    tl = json.loads((tmp_path / "timeline.json").read_text())
    prov = next(a for a in tl["assets"] if a["id"] == "narration")["provenance"]
    assert (prov["engine"], prov["voice"], prov["speed"]) == ("kokoro", "bm_george", 1.2)


def test_director_uses_the_jobs_voice():
    from video_studio.director.voice import voice_for
    from video_studio.templates import get_template

    ctx = mock.Mock()
    ctx.template, ctx.settings.kokoro_voice = get_template("bold"), "af_heart"
    ctx.deps.voice = None
    assert voice_for(ctx) == "af_heart"
    ctx.deps.voice = "bf_emma"
    assert voice_for(ctx) == "bf_emma"


# --- per-template default voices (VS-11-004) ------------------------------------------------------------------------


def test_every_template_voice_follows_the_kokoro_convention():
    from video_studio.templates import TEMPLATES

    named = {t.id: t.voice for t in TEMPLATES.values() if t.voice}
    assert TEMPLATES["bold"].voice is None  # the default template keeps the server voice
    assert len(set(named.values())) == len(named) >= 5  # each named voice is distinct to its template's tone
    for voice_id in named.values():
        assert voices.parse_voice_id(voice_id) is not None, voice_id


def test_template_voice_used_when_installed_else_server_voice(tmp_path):
    from video_studio.templates import get_template

    s = Settings(
        tts_provider="kokoro",
        kokoro_voices=_voices_file(tmp_path / "v.bin", ["af_heart", "bm_george", "af_nicole"]),
        data_dir=tmp_path,
    )
    assert build_providers(s, get_template("vintage-film")).tts.voice == "bm_george"
    assert build_providers(s, get_template("vintage-film")).tts.lang == "en-gb"
    assert build_providers(s, get_template("calm")).tts.voice == "af_nicole"
    # am_michael is not in this voices file: the server voice narrates instead of failing the job.
    assert build_providers(s, get_template("cinematic")).tts.voice == s.kokoro_voice == "af_heart"
    assert build_providers(s, get_template("bold")).tts.voice == "af_heart"
    # A job's own voice wins over its template's.
    assert build_providers(s, get_template("vintage-film"), voice="af_nicole").tts.voice == "af_nicole"
    # Missing voices file: server voice.
    missing = Settings(tts_provider="kokoro", kokoro_voices=tmp_path / "nope.bin", data_dir=tmp_path)
    assert build_providers(missing, get_template("vintage-film")).tts.voice == missing.kokoro_voice


def test_espeak_server_ignores_template_voices():
    from video_studio.templates import get_template

    tts = build_providers(Settings(tts_provider="espeak"), get_template("vintage-film")).tts
    assert isinstance(tts, EspeakTTS) and tts.voice == "en-us"


def test_director_falls_back_when_the_template_voice_is_missing(tmp_path):
    from video_studio.director.voice import voice_for
    from video_studio.templates import get_template

    ctx = mock.Mock()
    ctx.settings = Settings(
        tts_provider="kokoro", kokoro_voices=_voices_file(tmp_path / "v.bin", ["af_heart", "bm_george"])
    )
    ctx.deps.voice = None
    ctx.template = get_template("vintage-film")
    assert voice_for(ctx) == "bm_george"
    ctx.template = get_template("cinematic")
    assert voice_for(ctx) == "af_heart"


def test_templates_api_lists_each_templates_voice():
    from video_studio.templates import TEMPLATES, catalog

    assert {e["id"]: e["voice"] for e in catalog()} == {t.id: t.voice for t in TEMPLATES.values()}


# --- API ------------------------------------------------------------------------------------------------------------


@pytest.fixture
def kokoro_env(tmp_path, monkeypatch):
    monkeypatch.setenv("VS_TTS_PROVIDER", "kokoro")
    monkeypatch.setenv("VS_KOKORO_VOICES", str(_voices_file(tmp_path / "voices.bin")))
    monkeypatch.setenv("VS_DATA_DIR", str(tmp_path))
    renders = []

    def fake_synth(settings):
        def run(text, out, voice):
            renders.append(voice.id)
            _wav(out)

        return run

    monkeypatch.setattr(voices, "_kokoro_synthesize", fake_synth)
    get_settings.cache_clear()
    yield renders
    get_settings.cache_clear()


@pytest.fixture
def no_enqueue(monkeypatch):
    calls = []
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: calls.append(job_id))
    return calls


@pytest.mark.db
def test_api_lists_installed_voices(client, make_tenant, kokoro_env):
    _, h = make_tenant()
    r = client.get("/v1/voices", headers=h)
    assert r.status_code == 200
    by_id = {v["id"]: v for v in r.json()}
    assert set(by_id) == {"af_heart", "bf_emma", "ff_siwis", "jm_kumo", "zf_xiaobei"}
    assert by_id["bf_emma"] == {
        "id": "bf_emma",
        "name": "Emma",
        "language": "en-gb",
        "language_name": "British English",
        "gender": "female",
        "preview_url": "/v1/voices/bf_emma/preview",
        "provider": "kokoro",
    }
    assert client.get("/v1/voices").status_code == 401
    assert client.get("/v1/voices", headers={"Authorization": "Bearer nope"}).status_code == 401


@pytest.mark.db
def test_api_voices_empty_under_espeak(client, make_tenant, monkeypatch):
    monkeypatch.setenv("VS_TTS_PROVIDER", "espeak")
    get_settings.cache_clear()
    try:
        _, h = make_tenant()
        assert client.get("/v1/voices", headers=h).json() == []
        assert client.get("/v1/voices/af_heart/preview", headers=h).status_code == 404
        r = client.post("/v1/jobs", json={"topic": "How tides work", "voice": "af_heart"}, headers=h)
        assert r.status_code == 422 and "kokoro" in r.text
    finally:
        get_settings.cache_clear()


@pytest.mark.db
def test_api_preview_is_cached_and_authenticated(client, make_tenant, kokoro_env):
    _, ha = make_tenant("a")
    _, hb = make_tenant("b")
    r = client.get("/v1/voices/ff_siwis/preview", headers=ha)
    assert r.status_code == 200 and r.headers["content-type"] == "audio/wav" and r.content[:4] == b"RIFF"
    assert client.get("/v1/voices/ff_siwis/preview", headers=hb).content == r.content
    assert kokoro_env == ["ff_siwis"]  # rendered once, then served from the cache
    assert client.get("/v1/voices/ff_siwis/preview").status_code == 401
    assert client.get("/v1/voices/bm_george/preview", headers=ha).status_code == 404
    assert client.get("/v1/voices/..%2Fsecret/preview", headers=ha).status_code == 404


@pytest.mark.db
def test_api_preview_failure_is_503(client, make_tenant, kokoro_env, monkeypatch):
    def broken(settings):
        def run(text, out, voice):
            raise ProviderError("kokoro sidecar timed out", retryable=True)

        return run

    monkeypatch.setattr(voices, "_kokoro_synthesize", broken)
    _, h = make_tenant()
    assert client.get("/v1/voices/af_heart/preview", headers=h).status_code == 503


@pytest.mark.db
def test_api_job_voice_and_speed_validation(client, make_tenant, kokoro_env, no_enqueue):
    _, h = make_tenant()
    topic = "How tides work"
    for bad in (
        {"voice": "bm_george"},  # valid id, not installed
        {"voice": "xx_bogus"},
        {"voice": "../etc"},
        {"voice": 5},
        {"speed": 0.69},
        {"speed": 1.31},
        {"speed": "fast"},
        {"speed": None, "voice": ""},
    ):
        r = client.post("/v1/jobs", json={"topic": topic, **bad}, headers=h)
        assert r.status_code == 422, (bad, r.text)
    up = {"source_upload_id": str(uuid.uuid4()), "voice": "af_heart"}
    assert client.post("/v1/jobs", json=up, headers=h).status_code == 422
    batch = {"name": "b", "topics": [topic], "voice": "bm_george"}
    assert client.post("/v1/batches", json=batch, headers=h).status_code == 422
    assert client.post("/v1/batches", json={**batch, "voice": None, "speed": 2}, headers=h).status_code == 422
    assert no_enqueue == []


@pytest.mark.db
def test_api_job_records_voice_with_idempotency_and_isolation(client, make_tenant, kokoro_env, no_enqueue):
    _, ha = make_tenant("a")
    _, hb = make_tenant("b")
    key = {**ha, "Idempotency-Key": "voice-1"}
    body = {"topic": "How tides work", "voice": "bf_emma", "speed": 1.2}
    r = client.post("/v1/jobs", json=body, headers=key)
    assert r.status_code == 202, r.text
    job = r.json()
    assert job["options"] == {"voice": "bf_emma", "speed": 1.2} and len(no_enqueue) == 1
    assert client.post("/v1/jobs", json=body, headers=key).json()["id"] == job["id"] and len(no_enqueue) == 1
    for changed in ({**body, "voice": "af_heart"}, {**body, "speed": 1.1}, {"topic": body["topic"]}):
        r = client.post("/v1/jobs", json=changed, headers=key)
        assert r.status_code == 409 and ("voice" in r.text or "speed" in r.text)
    assert client.get(f"/v1/jobs/{job['id']}", headers=hb).status_code == 404
    assert client.get(f"/v1/jobs/{job['id']}/files", headers=hb).status_code == 404
    assert client.post(f"/v1/jobs/{job['id']}/cancel", headers=hb).status_code == 404
    only_speed = client.post("/v1/jobs", json={"topic": "How tides work", "speed": 0.7}, headers=ha).json()
    assert only_speed["options"] == {"speed": 0.7}


@pytest.mark.db
def test_api_batch_applies_voice_to_every_job(client, make_tenant, kokoro_env, no_enqueue):
    _, ha = make_tenant("a")
    _, hb = make_tenant("b")
    body = {"name": "tides", "topics": ["How tides work", "Why the sea is salty"], "voice": "jm_kumo", "speed": 0.9}
    r = client.post("/v1/batches", json=body, headers=ha)
    assert r.status_code == 202, r.text
    batch = r.json()
    assert [j["options"] for j in batch["jobs"]] == [{"voice": "jm_kumo", "speed": 0.9}] * 2
    assert client.get(f"/v1/batches/{batch['id']}", headers=hb).status_code == 404
    assert client.get(f"/v1/jobs/{batch['jobs'][0]['id']}", headers=hb).status_code == 404
    plain = client.post("/v1/batches", json={"name": "p", "topics": ["How tides work"]}, headers=ha).json()
    assert plain["jobs"][0]["options"] is None


@pytest.mark.db
def test_worker_passes_the_jobs_voice_to_the_providers(make_tenant, kokoro_env, monkeypatch):
    from video_studio import jobs, pipeline
    from video_studio.db import Job, session_scope

    tenant_id, _ = make_tenant()
    with session_scope() as db:
        job = Job(tenant_id=uuid.UUID(tenant_id), topic="How tides work", options={"voice": "bf_emma", "speed": 1.2})
        db.add(job)
        db.flush()
        job_id = job.id
    seen = {}

    def fake_run(topic, directory, providers, settings, **kw):
        seen["tts"] = providers.tts
        raise ProviderError("stop here", retryable=False)

    monkeypatch.setattr(jobs, "run_pipeline", fake_run)
    monkeypatch.setattr(pipeline, "build_director", mock.Mock())
    jobs.execute(job_id, get_settings(), None, final_attempt=True)
    tts = seen["tts"]
    assert isinstance(tts, KokoroProcessTTS) and (tts.voice, tts.speed, tts.lang) == ("bf_emma", 1.2, "en-gb")


# --- CLI ----------------------------------------------------------------------------------------------------------


def test_cli_speed_and_voice_flags():
    import argparse

    from video_studio import cli

    assert cli._speed("1.2") == 1.2
    for bad in ("fast", "0.5", "1.31"):
        with pytest.raises(argparse.ArgumentTypeError):
            cli._speed(bad)
    assert cli._voice_kwargs(argparse.Namespace(voice="bf_emma", speed=None)) == {"voice": "bf_emma"}
    assert cli._voice_kwargs(argparse.Namespace()) == {}


def test_cli_render_refuses_a_voice_on_espeak(monkeypatch, tmp_path):
    from video_studio import cli

    monkeypatch.setenv("VS_TTS_PROVIDER", "espeak")
    get_settings.cache_clear()
    try:
        with pytest.raises(SystemExit, match="kokoro"):
            cli.main(["render", "How tides work", "--out", str(tmp_path), "--voice", "bf_emma"])
    finally:
        get_settings.cache_clear()
