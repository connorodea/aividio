"""Bring-your-own Voicebox (VS-11-005): URL rules, SSRF guards, protocol, narrator, sealed token, API and isolation."""

import json
import socket
import uuid
import wave
from pathlib import Path

import httpx
import pytest

from tests.fake_voicebox import PUBLIC_IP, FakeVoicebox, wav_bytes
from video_studio import tenant_secrets
from video_studio import voicebox as service
from video_studio.config import get_settings
from video_studio.providers import netguard
from video_studio.providers import voicebox as vb
from video_studio.providers.base import ProviderError

TOKEN = "vb-secret-token-123"  # a test value


def _resolve_seq(monkeypatch, *answers):
    """Each DNS lookup returns the next answer (the last one repeats): simulates DNS rebinding."""
    calls = []

    def fake(host, port, *a, **k):
        ip = answers[min(len(calls), len(answers) - 1)]
        calls.append((host, ip))
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    monkeypatch.setattr(netguard, "_resolve", fake)
    return calls


def _client(fake: FakeVoicebox, token: str | None = None, **kw) -> vb.VoiceboxClient:
    return vb.VoiceboxClient(f"https://{fake.host}", token, transport=fake.transport, **kw)


# --- URL rules ------------------------------------------------------------------------------------------------------


def test_normalize_base_url():
    assert vb.normalize_base_url(" HTTPS://VB.Example.com/api/ ") == "https://vb.example.com/api"
    assert vb.normalize_base_url("https://vb.example.com:443") == "https://vb.example.com"
    assert vb.normalize_base_url("https://vb.example.com:8443/") == "https://vb.example.com:8443"
    for bad, why in [
        ("http://vb.example.com", "https"),
        ("vb.example.com", "https"),
        ("ftp://vb.example.com", "https"),
        ("https://user:pw@vb.example.com", "token field"),
        ("https://vb.example.com/?a=1", "query"),
        ("https://vb.example.com/#x", "query or fragment"),
        ("https://", "no host"),
        ("https://vb.example.com:99999", "port"),
    ]:
        with pytest.raises(ValueError, match=why):
            vb.normalize_base_url(bad)


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.5", "172.18.0.3", "192.168.1.1", "169.254.169.254", "::1"])
def test_private_addresses_are_refused_before_any_connection(monkeypatch, ip):
    _resolve_seq(monkeypatch, ip)
    fake = FakeVoicebox()
    with pytest.raises(ProviderError, match="non-public") as err:
        _client(fake).health()
    assert err.value.retryable is False and fake.requests == []
    with pytest.raises(ProviderError, match="non-public"):
        vb.check_public("https://vb.example.com")


def test_dns_rebinding_is_caught_on_the_next_request(monkeypatch):
    calls = _resolve_seq(monkeypatch, PUBLIC_IP, "10.0.0.7")
    fake = FakeVoicebox()
    client = _client(fake)
    assert client.profiles()  # first lookup public: connects to that address (the fake asserts it)
    with pytest.raises(ProviderError, match="non-public"):
        client.profiles()  # re-resolved per request: the private answer is refused
    assert len(fake.requests) == 1 and [ip for _h, ip in calls] == [PUBLIC_IP, "10.0.0.7"]


def test_redirect_to_a_private_host_is_refused(monkeypatch):
    def fake(host, port, *a, **k):
        ip = "10.1.2.3" if host == "internal.example" else PUBLIC_IP
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    monkeypatch.setattr(netguard, "_resolve", fake)
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(302, headers={"location": "https://internal.example/health"})

    client = vb.VoiceboxClient("https://vb.example.com", TOKEN, transport=httpx.MockTransport(handler))
    with pytest.raises(ProviderError, match="non-public"):
        client.health()
    assert len(seen) == 1


def test_redirect_to_http_or_in_a_loop_is_refused():
    def to_http(request):
        return httpx.Response(301, headers={"location": "http://vb.example.com/health"})

    with pytest.raises(ProviderError, match="non-https"):
        vb.VoiceboxClient("https://vb.example.com", transport=httpx.MockTransport(to_http)).health()

    def loop(request):
        return httpx.Response(307, headers={"location": "/health"})

    with pytest.raises(ProviderError, match="too many"):
        vb.VoiceboxClient("https://vb.example.com", transport=httpx.MockTransport(loop)).health()


def test_token_is_not_sent_to_a_redirect_on_another_host():
    seen = []

    def handler(request):
        seen.append(request)
        if request.headers["host"] == "vb.example.com":
            return httpx.Response(302, headers={"location": "https://cdn.example.net/profiles"})
        return httpx.Response(200, json=[])

    vb.VoiceboxClient("https://vb.example.com", TOKEN, transport=httpx.MockTransport(handler)).profiles()
    assert seen[0].headers["authorization"] == f"Bearer {TOKEN}"
    assert "authorization" not in seen[1].headers and seen[1].headers["host"] == "cdn.example.net"


def test_response_size_is_capped():
    big = httpx.MockTransport(lambda r: httpx.Response(200, content=b"[" + b" " * (vb.JSON_CAP_BYTES + 10) + b"]"))
    with pytest.raises(ProviderError, match="more than") as err:
        vb.VoiceboxClient("https://vb.example.com", transport=big).profiles()
    assert err.value.retryable is False


def test_errors_name_the_host_never_the_token():
    cases = [
        (lambda r: httpx.Response(401, json={"detail": "no"}), "refused the request", False),
        (lambda r: httpx.Response(503, json={"detail": "busy"}), "HTTP 503: busy", True),
        (lambda r: httpx.Response(429), "HTTP 429", True),
        (lambda r: httpx.Response(400, json={"detail": "bad"}), "HTTP 400", False),
        (lambda r: httpx.Response(200, content=b"<html>"), "not JSON", False),
    ]
    for handler, msg, retryable in cases:
        with pytest.raises(ProviderError, match=msg) as err:
            vb.VoiceboxClient("https://vb.example.com:8443", TOKEN, transport=httpx.MockTransport(handler)).profiles()
        assert err.value.retryable is retryable and "vb.example.com:8443" in str(err.value)
        assert TOKEN not in str(err.value)

    def timeout(request):
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(ProviderError, match="timed out") as err:
        vb.VoiceboxClient("https://vb.example.com", TOKEN, transport=httpx.MockTransport(timeout)).profiles()
    assert err.value.retryable is True
    fake = FakeVoicebox()
    fake.down = True
    with pytest.raises(ProviderError, match="could not be reached") as err:
        _client(fake, TOKEN).profiles()
    assert err.value.retryable is True and TOKEN not in str(err.value)


# --- protocol and narrator --------------------------------------------------------------------------------------------


def test_health_profiles_and_token():
    fake = FakeVoicebox(token=TOKEN)
    with pytest.raises(ProviderError, match="refused"):
        _client(fake).health()
    client = _client(fake, TOKEN)
    assert client.health() == {"status": "healthy", "model_loaded": False, "gpu_type": "MPS", "version": "0.6.0"}
    assert [(p.id, p.name, p.language) for p in client.profiles()] == [
        ("p-heart", "Heart", "en"),
        ("p-clone", "My clone", "fr"),
    ]


def test_profiles_with_bad_ids_are_dropped():
    fake = FakeVoicebox(profiles=[{"id": "../x", "name": "evil"}, {"id": "ok-1", "name": "  A   b "}, "nope"])
    assert [(p.id, p.name) for p in _client(fake).profiles()] == [("ok-1", "A b")]


def test_a_non_voicebox_server_is_named_as_such():
    t = httpx.MockTransport(lambda r: httpx.Response(200, json={"hello": "world"}))
    with pytest.raises(ProviderError, match="like a Voicebox server"):
        vb.VoiceboxClient("https://example.com", transport=t).health()


def _tts(fake, **kw):
    return vb.VoiceboxTTS(lambda: _client(fake), "p-clone", **kw)


def _fmt(path: Path):
    with wave.open(str(path), "rb") as w:
        return w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes() / w.getframerate()


def test_synthesize_polls_downloads_and_converts_to_mono_pcm(tmp_path, monkeypatch):
    monkeypatch.setattr(vb.time, "sleep", lambda s: None)
    fake = FakeVoicebox(polls=3)
    tts = _tts(fake)
    out = tts.synthesize("Bonjour tout le monde.", tmp_path / "a" / "line.wav")
    ch, width, rate, secs = _fmt(out)
    assert (ch, width, rate) == (1, 2, 22050) and abs(secs - 0.6) < 0.05
    gen = next(iter(fake.generations.values()))
    assert gen["body"] == {"profile_id": "p-clone", "text": "Bonjour tout le monde.", "language": "fr"}
    assert gen["polls"] == 3 and (tts.name, tts.voice) == ("voicebox", "voicebox:p-clone")
    assert not list((tmp_path / "a").glob(".vb-*"))  # the downloaded original is removed


def test_speed_changes_the_tempo(tmp_path):
    out = _tts(FakeVoicebox(), speed=1.25).synthesize("Hello there.", tmp_path / "fast.wav")
    assert abs(_fmt(out)[3] - 0.6 / 1.25) < 0.05


def test_missing_profile_fails_without_falling_back(tmp_path):
    fake = FakeVoicebox(profiles=[{"id": "other", "name": "Other"}])
    with pytest.raises(ProviderError, match="no voice profile p-clone") as err:
        _tts(fake).synthesize("Hello.", tmp_path / "x.wav")
    assert err.value.retryable is False and "vb.example.com" in str(err.value) and not fake.generations


def test_failed_generation_is_not_retried(tmp_path):
    fake = FakeVoicebox()
    fake.fail_generation = "CUDA out of memory"
    with pytest.raises(ProviderError, match="failed to generate speech: CUDA out of memory") as err:
        _tts(fake).synthesize("Hello.", tmp_path / "x.wav")
    assert err.value.retryable is False


def test_generation_deadline_is_retryable():
    fake = FakeVoicebox(polls=10**6)
    client = _client(fake)
    gid = client.generate(client.profiles()[0], "Hello.")
    now = [0.0]

    def sleep(s):
        now[0] += s

    with pytest.raises(ProviderError, match="within 5s") as err:
        client.wait(gid, 5, poll_s=1, sleep=sleep, clock=lambda: now[0])
    assert err.value.retryable is True and fake.generations[gid]["polls"] == 6


def test_undecodable_audio_is_a_clear_error(tmp_path):
    fake = FakeVoicebox()
    fake.audio = b"this is not audio"
    with pytest.raises(ProviderError, match="cannot be decoded") as err:
        _tts(fake).synthesize("Hello.", tmp_path / "x.wav")
    assert err.value.retryable is False and not (tmp_path / "x.wav").exists()


def test_empty_text_is_refused(tmp_path):
    with pytest.raises(ProviderError, match="empty"):
        _tts(FakeVoicebox()).synthesize("  ", tmp_path / "x.wav")


# --- sealed token -----------------------------------------------------------------------------------------------------


def test_token_is_sealed_per_tenant():
    a, b = uuid.uuid4(), uuid.uuid4()
    sealed = tenant_secrets.seal("s3cret", a, TOKEN)
    assert TOKEN not in sealed and sealed.startswith("v1:")
    assert tenant_secrets.open_("s3cret", a, sealed) == TOKEN
    for secret, tenant in [("s3cret", b), ("rotated", a)]:
        with pytest.raises(tenant_secrets.SecretError):
            tenant_secrets.open_(secret, tenant, sealed)
    with pytest.raises(tenant_secrets.SecretError, match="VS_SIGNING_SECRET"):
        tenant_secrets.seal("", a, TOKEN)


def test_voice_id_parsing():
    assert service.profile_id_of("voicebox:9f531aea-266f-4951") == "9f531aea-266f-4951"
    for bad in (None, "af_heart", "voicebox:", "voicebox:../etc", "voicebox:a b"):
        assert service.profile_id_of(bad) is None


# --- API ------------------------------------------------------------------------------------------------------------


@pytest.fixture
def fake_vb(monkeypatch):
    fake = FakeVoicebox(token=TOKEN)
    monkeypatch.setattr(vb, "_test_transport", fake.transport)
    service._PROFILES.clear()
    yield fake
    service._PROFILES.clear()


@pytest.fixture
def no_enqueue(monkeypatch):
    calls = []
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: calls.append(job_id))
    return calls


def _connect(client, h, token=TOKEN, url="https://vb.example.com/"):
    body = {"base_url": url} if token is ... else {"base_url": url, "token": token}
    return client.put("/v1/integrations/voicebox", json=body, headers=h)


@pytest.mark.db
def test_api_connection_lifecycle_never_returns_the_token(client, make_tenant, fake_vb):
    tenant_id, h = make_tenant()
    assert client.get("/v1/integrations/voicebox", headers=h).status_code == 404
    r = _connect(client, h)
    assert r.status_code == 200 and TOKEN not in r.text
    assert (r.json()["base_url"], r.json()["has_token"]) == ("https://vb.example.com", True)
    got = client.get("/v1/integrations/voicebox", headers=h)
    assert got.json()["has_token"] is True and TOKEN not in got.text
    from video_studio.db import VoiceboxConnection, session_scope

    with session_scope() as db:
        row = db.get(VoiceboxConnection, uuid.UUID(tenant_id))
        assert row is not None
        stored = row.token_sealed
    assert TOKEN not in stored
    # Omitting the token keeps it; null removes it.
    assert _connect(client, h, token=..., url="https://vb.example.com/v2").json()["has_token"] is True
    assert _connect(client, h, token=None).json()["has_token"] is False
    assert client.delete("/v1/integrations/voicebox", headers=h).status_code == 204
    assert client.delete("/v1/integrations/voicebox", headers=h).status_code == 404


@pytest.mark.db
def test_api_refuses_http_and_private_urls(client, make_tenant, monkeypatch):
    _, h = make_tenant()
    r = _connect(client, h, url="http://vb.example.com")
    assert r.status_code == 422 and "https" in r.json()["detail"][0]["msg"]
    _resolve_seq(monkeypatch, "172.17.0.1")
    r = _connect(client, h, url="https://postgres.internal.example")
    assert r.status_code == 422 and "non-public" in r.json()["detail"][0]["msg"]
    assert client.get("/v1/integrations/voicebox", headers=h).status_code == 404


@pytest.mark.db
def test_api_test_connection_reports_success_and_errors(client, make_tenant, fake_vb):
    _, h = make_tenant()
    assert client.post("/v1/integrations/voicebox/test", headers=h).status_code == 404
    _connect(client, h)
    ok = client.post("/v1/integrations/voicebox/test", headers=h).json()
    assert ok == {
        "ok": True,
        "host": "vb.example.com",
        "status": "healthy",
        "model_loaded": False,
        "gpu_type": "MPS",
        "version": "0.6.0",
        "profiles": 2,
    }
    _connect(client, h, token="wrong")
    bad = client.post("/v1/integrations/voicebox/test", headers=h).json()
    assert bad["ok"] is False and "refused" in bad["error"] and "wrong" not in json.dumps(bad)
    fake_vb.down = True
    down = client.post("/v1/integrations/voicebox/test", headers=h).json()
    assert down["ok"] is False and down["retryable"] is True and "could not be reached" in down["error"]


@pytest.mark.db
def test_api_voices_list_the_voicebox_group(client, make_tenant, fake_vb):
    _, h = make_tenant()
    assert client.get("/v1/voices", headers=h).json() == []  # espeak server, no Voicebox
    _connect(client, h)
    r = client.get("/v1/voices", headers=h)
    entries = r.json()
    assert [(v["id"], v["provider"], v["name"]) for v in entries] == [
        ("voicebox:p-heart", "voicebox", "Heart"),
        ("voicebox:p-clone", "voicebox", "My clone"),
    ]
    assert entries[0]["preview_url"] == "/v1/voices/voicebox:p-heart/preview"
    n = len(fake_vb.requests)
    client.get("/v1/voices", headers=h)
    assert len(fake_vb.requests) == n  # served from the per-tenant cache
    fake_vb.down = True
    service._PROFILES.clear()
    r = client.get("/v1/voices", headers=h)
    assert r.status_code == 200 and r.json() == [] and "could not be reached" in r.headers["x-voicebox-error"]


@pytest.mark.db
def test_api_voicebox_preview_is_cached_per_tenant(client, make_tenant, fake_vb):
    _, h = make_tenant()
    _connect(client, h)
    r = client.get("/v1/voices/voicebox:p-heart/preview", headers=h)
    assert r.status_code == 200 and r.headers["content-type"] == "audio/wav" and r.content[:4] == b"RIFF"
    assert len(fake_vb.generations) == 1
    assert client.get("/v1/voices/voicebox:p-heart/preview", headers=h).status_code == 200
    assert len(fake_vb.generations) == 1
    assert client.get("/v1/voices/voicebox:nope/preview", headers=h).status_code == 404
    _, other = make_tenant("other")
    assert client.get("/v1/voices/voicebox:p-heart/preview", headers=other).status_code == 404


@pytest.mark.db
def test_api_jobs_accept_a_voicebox_voice(client, make_tenant, fake_vb, no_enqueue):
    _, h = make_tenant()
    body = {"topic": "How tides work", "voice": "voicebox:p-clone"}
    r = client.post("/v1/jobs", json=body, headers=h)
    assert r.status_code == 422 and "Voicebox connection" in r.json()["detail"][0]["msg"]
    _connect(client, h)
    r = client.post("/v1/jobs", json={**body, "voice": "voicebox:gone"}, headers=h)
    assert r.status_code == 422 and "no voice profile" in r.json()["detail"][0]["msg"]
    assert "gone" not in r.text  # the profile id the caller sent is not repeated back
    r = client.post("/v1/jobs", json=body, headers=h)
    assert r.status_code == 202 and len(no_enqueue) == 1
    from video_studio.db import Job, session_scope

    with session_scope() as db:
        assert db.get(Job, uuid.UUID(r.json()["id"])).options == {"voice": "voicebox:p-clone"}
    r = client.post(
        "/v1/batches", json={"name": "b", "topics": ["How tides work"], "voice": "voicebox:p-heart"}, headers=h
    )
    assert r.status_code == 202
    fake_vb.down = True
    service._PROFILES.clear()
    r = client.post("/v1/jobs", json=body, headers=h)
    assert r.status_code == 503 and "could not be reached" in r.json()["detail"]
    for bad in ("voicebox:../x", "voicebox:" + "a" * 70):
        assert client.post("/v1/jobs", json={**body, "voice": bad}, headers=h).status_code == 422


@pytest.mark.db
def test_api_isolation_between_tenants(client, make_tenant, fake_vb, no_enqueue):
    _, a = make_tenant("a")
    _, b = make_tenant("b")
    _connect(client, a)
    assert client.get("/v1/integrations/voicebox", headers=b).status_code == 404
    assert client.post("/v1/integrations/voicebox/test", headers=b).status_code == 404
    assert client.delete("/v1/integrations/voicebox", headers=b).status_code == 404
    assert client.get("/v1/voices", headers=b).json() == []
    r = client.post("/v1/jobs", json={"topic": "How tides work", "voice": "voicebox:p-heart"}, headers=b)
    assert r.status_code == 422
    assert client.get("/v1/integrations/voicebox", headers=a).status_code == 200


@pytest.mark.db
def test_worker_narrates_with_the_tenants_voicebox_or_fails_clearly(make_tenant, fake_vb, monkeypatch, tmp_path):
    from video_studio import jobs
    from video_studio.db import Job, JobStatus, VoiceboxConnection, session_scope
    from video_studio.tenant_secrets import seal

    tenant_id, _ = make_tenant()
    tid = uuid.UUID(tenant_id)
    settings = get_settings()
    with session_scope() as db:
        db.add(
            VoiceboxConnection(
                tenant_id=tid, base_url="https://vb.example.com", token_sealed=seal(settings.signing_secret, tid, TOKEN)
            )
        )
        job = Job(tenant_id=tid, topic="How tides work", options={"voice": "voicebox:p-clone", "speed": 1.1})
        db.add(job)
        db.flush()
        job_id = job.id
    seen = {}

    def fake_run(topic, directory, providers, settings, **kw):
        seen["tts"] = providers.tts
        seen["wav"] = providers.tts.synthesize("Hello there.", tmp_path / "line.wav")
        raise ProviderError("stop here", retryable=False)

    monkeypatch.setattr(jobs, "run_pipeline", fake_run)
    jobs.execute(job_id, settings, None, final_attempt=True)
    assert (seen["tts"].name, seen["tts"].voice, seen["tts"].speed) == ("voicebox", "voicebox:p-clone", 1.1)
    assert _fmt(seen["wav"])[:3] == (1, 2, 22050)

    with session_scope() as db:
        db.delete(db.get(VoiceboxConnection, tid))
        job = Job(tenant_id=tid, topic="How tides work", options={"voice": "voicebox:p-clone"})
        db.add(job)
        db.flush()
        job_id = job.id
    monkeypatch.setattr(
        jobs, "run_pipeline", lambda t, d, providers, s, **kw: providers.tts.synthesize("Hi.", tmp_path / "x.wav")
    )
    assert jobs.execute(job_id, settings, None, final_attempt=True) == JobStatus.FAILED
    with session_scope() as db:
        err = db.get(Job, job_id).error
    assert "needs a Voicebox connection" in err


@pytest.mark.render
def test_full_render_with_a_voicebox_narrator(tmp_path, monkeypatch):
    from video_studio.config import Settings
    from video_studio.pipeline import Providers, run_pipeline
    from video_studio.providers.offline import DeterministicScriptProvider, ProceduralMediaProvider

    monkeypatch.setattr(vb.time, "sleep", lambda s: None)
    fake = FakeVoicebox()
    fake.audio = wav_bytes(1500)
    providers = Providers(DeterministicScriptProvider(), ProceduralMediaProvider(), _tts(fake))
    summary = run_pipeline("How tides work", tmp_path, providers, Settings())
    narr = json.loads((tmp_path / "narration.json").read_text())
    assert (narr["engine"], narr["voice"]) == ("voicebox", "voicebox:p-clone")
    assert summary["duration_ms"] > 0 and (tmp_path / "output.mp4").stat().st_size > 0


# --- SEC-1: the tenant's server picks the bytes, so ffmpeg must only ever see audio it was told to expect -------------

HOSTILE_BODIES = {
    "hls": b"#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:0\n#EXTINF:10.0,\nfile:///etc/passwd\n#EXT-X-ENDLIST\n",
    "ffconcat": b"ffconcat version 1.0\nfile '/etc/passwd'\n",
}


@pytest.mark.parametrize("kind", sorted(HOSTILE_BODIES))
def test_to_wav_refuses_non_audio_before_ffmpeg_runs(tmp_path, monkeypatch, kind):
    calls = []
    monkeypatch.setattr(vb, "run_bounded", lambda *a, **kw: calls.append((a, kw)))
    with pytest.raises(ProviderError, match="not WAV, MP3 or M4A") as err:
        vb.to_wav(HOSTILE_BODIES[kind], tmp_path / "out.wav", host="vb.example.com")
    assert err.value.retryable is False
    assert calls == []  # ffmpeg never saw the playlist
    assert not list(tmp_path.glob(".vb-*")) and not (tmp_path / "out.wav").exists()


def test_hostile_server_body_fails_the_narration_without_running_ffmpeg(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(vb, "run_bounded", lambda *a, **kw: calls.append(a))
    fake = FakeVoicebox()
    fake.audio = HOSTILE_BODIES["hls"]
    with pytest.raises(ProviderError, match="not WAV, MP3 or M4A"):
        _tts(fake).synthesize("Hello.", tmp_path / "x.wav")
    assert calls == []


def test_to_wav_forces_the_sniffed_demuxer_local_files_only_and_cpu_limits(tmp_path, monkeypatch):
    seen = {}
    real_run = vb.run_bounded

    def spy(cmd, *a, **kw):
        seen["cmd"], seen["kw"] = list(cmd), kw
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr(vb, "run_bounded", spy)
    out = vb.to_wav(wav_bytes(), tmp_path / "ok.wav")
    assert _fmt(out)[:3] == (1, 2, 22050)
    cmd = seen["cmd"]
    i = cmd.index("-i")
    pre = cmd[:i]
    assert pre[pre.index("-protocol_whitelist") + 1] == "file"
    assert pre[pre.index("-f") + 1] == "wav"
    assert seen["kw"].get("cpu_limit", True) is True
    assert "preexec_fn" not in seen["kw"]


@pytest.mark.db
def test_voice_preview_upstream_failure_is_not_echoed(client, make_tenant, fake_vb, monkeypatch):
    from video_studio import voicebox
    from video_studio.providers.base import ProviderError

    _, h = make_tenant()
    assert _connect(client, h).status_code == 200

    def fail(*_a, **_k):
        raise ProviderError("Voicebox at vb.example.com failed: SEC9-MARKER-do-not-echo-7f3a", retryable=True)

    monkeypatch.setattr(voicebox, "preview", fail)
    r = client.get("/v1/voices/voicebox:p-heart/preview", headers=h)
    assert r.status_code == 502
    assert "SEC9-MARKER" not in r.text
