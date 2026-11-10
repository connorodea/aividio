import array
import json
import os
import stat
import time as time_mod
from pathlib import Path

import httpx
import pytest
from PIL import Image
from rich.console import Console

import video_studio.client as client_mod
import video_studio.tui as tui
from video_studio.client import Client, ClientConfig, ClientError


def _render(renderable) -> str:
    c = Console(width=120, record=True, color_system=None)
    c.print(renderable)
    return c.export_text()


def _mock(handler) -> httpx.Client:
    return httpx.Client(base_url="http://api", transport=httpx.MockTransport(handler))


# ---------------------------------------------------------------- config


def test_config_load_requires_login(monkeypatch, tmp_path):
    monkeypatch.setattr(client_mod, "CONFIG_PATH", tmp_path / "missing.json")
    monkeypatch.delenv("VS_API_URL", raising=False)
    monkeypatch.delenv("VS_API_KEY", raising=False)
    with pytest.raises(ClientError, match="not logged in"):
        ClientConfig.load()


def test_config_load_file_fallback_and_env_precedence(monkeypatch, tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"url": "http://file/", "api_key": "filekey"}))
    monkeypatch.setattr(client_mod, "CONFIG_PATH", path)
    monkeypatch.delenv("VS_API_URL", raising=False)
    monkeypatch.delenv("VS_API_KEY", raising=False)
    cfg = ClientConfig.load()
    assert cfg.url == "http://file" and cfg.api_key == "filekey"
    monkeypatch.setenv("VS_API_URL", "http://env/")
    monkeypatch.setenv("VS_API_KEY", "envkey")
    cfg = ClientConfig.load()
    assert cfg.url == "http://env" and cfg.api_key == "envkey"


def test_config_save_atomic_and_private(monkeypatch, tmp_path):
    path = tmp_path / "sub" / "config.json"
    monkeypatch.setattr(client_mod, "CONFIG_PATH", path)
    returned = ClientConfig("http://x", "k").save()
    assert returned == path and path.exists()
    assert not path.with_suffix(".tmp").exists()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text()) == {"url": "http://x", "api_key": "k"}


def test_config_save_never_creates_a_readable_file(monkeypatch, tmp_path):
    """The key file is 0600 from the moment it exists, even under a permissive umask (PR-02 review)."""
    path = tmp_path / "config.json"
    monkeypatch.setattr(client_mod, "CONFIG_PATH", path)
    created = []
    real_open = os.open

    def spy_open(name, flags, mode=0o777, *a, **k):
        fd = real_open(name, flags, mode, *a, **k)
        if flags & os.O_CREAT:
            created.append((Path(name).name, stat.S_IMODE(os.fstat(fd).st_mode)))
        return fd

    monkeypatch.setattr(client_mod.os, "open", spy_open)
    old_umask = os.umask(0)
    try:
        ClientConfig("http://x", "k").save()
    finally:
        os.umask(old_umask)
    assert created == [("config.tmp", 0o600)]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


# ---------------------------------------------------------------- client GETs


def test_get_retries_then_succeeds(monkeypatch):
    sleeps = []
    monkeypatch.setattr(time_mod, "sleep", lambda s: sleeps.append(s))
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] < 3:
            raise httpx.RemoteProtocolError("closed")
        return httpx.Response(200, json={"days": 7})

    c = Client(ClientConfig("http://api", "k"), http=_mock(handler))
    assert c.analytics(days=7) == {"days": 7}
    assert calls["n"] == 3 and sleeps == [0.5, 1.0]


def test_get_gives_up_after_three_transport_errors(monkeypatch):
    monkeypatch.setattr(time_mod, "sleep", lambda s: None)
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        raise httpx.ConnectError("nope")

    c = Client(ClientConfig("http://api", "k"), http=_mock(handler))
    with pytest.raises(httpx.ConnectError):
        c.health()
    assert calls["n"] == 3


def test_post_is_not_retried(monkeypatch):
    monkeypatch.setattr(time_mod, "sleep", lambda s: None)
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        raise httpx.ConnectError("nope")

    c = Client(ClientConfig("http://api", "k"), http=_mock(handler))
    with pytest.raises(httpx.ConnectError):
        c.create_job("topic")
    assert calls["n"] == 1


def test_error_mapping_json_and_text_detail():
    def handler(request):
        if request.url.path == "/v1/jobs/j1":
            return httpx.Response(404, json={"detail": "no such job"})
        return httpx.Response(500, text="boom-boom")

    c = Client(ClientConfig("http://api", "k"), http=_mock(handler))
    with pytest.raises(ClientError, match="HTTP 404: no such job"):
        c.job("j1")
    with pytest.raises(ClientError, match="HTTP 500: boom-boom"):
        c.health()


def test_client_endpoints_payload_and_params():
    seen = []

    def handler(request):
        seen.append(
            (
                request.method,
                request.url.path,
                dict(request.url.params),
                json.loads(request.content or b"{}"),
                dict(request.headers),
            )
        )
        path = request.url.path
        if path == "/v1/jobs" and request.method == "POST":
            return httpx.Response(200, json={"id": "job1"})
        if path == "/v1/jobs/job1/exports":
            return httpx.Response(200, json={"export": "e"})
        if path == "/v1/experiments":
            return httpx.Response(200, json={"id": "exp1"})
        if path == "/v1/experiments/exp1/observations":
            return httpx.Response(200, json={"ok": True})
        if path == "/v1/experiments/exp1":
            return httpx.Response(200, json={"id": "exp1", "arms": []})
        if path == "/v1/analytics":
            return httpx.Response(200, json={"rows": 3})
        if path == "/v1/recommendations":
            return httpx.Response(200, json={"best": "bold"})
        if path == "/v1/templates":
            return httpx.Response(200, json=["bold", "calm"])
        if path == "/v1/batches":
            return httpx.Response(200, json={"id": "b1"})
        if path == "/v1/batches/b1":
            return httpx.Response(200, json={"id": "b1", "jobs": []})
        if path == "/v1/jobs/job1":
            return httpx.Response(200, json={"id": "job1"})
        if path == "/v1/jobs/job1/purge":
            return httpx.Response(200, json={"id": "job1", "purged_at": "2026-01-01T00:00:00"})
        if path == "/v1/jobs/job1/cancel":
            return httpx.Response(200, json={"id": "job1", "status": "cancelled"})
        if path == "/v1/jobs/job1/files":
            return httpx.Response(200, json={"files": [{"name": "f.mp4"}]})
        if path == "/v1/jobs":
            return httpx.Response(200, json=[{"id": "job1"}])
        if path == "/v1/keys" and request.method == "GET":
            return httpx.Response(200, json=[{"id": "k1", "current": True}])
        if path == "/v1/keys":
            return httpx.Response(201, json={"id": "k2", "api_key": "vs_new"})
        if path == "/v1/keys/k1/revoke":
            return httpx.Response(200, json={"id": "k1", "active": False})
        if path == "/v1/keys/k1/rotate":
            return httpx.Response(201, json={"id": "k3", "api_key": "vs_rotated", "active": True})
        if path == "/v1/caption-fonts/f1":
            return httpx.Response(200, json={"id": "f1", "family": "Brand Sans"})
        if path == "/v1/drafts" and request.method == "POST":
            return httpx.Response(201, json={"id": "d1"})
        if path == "/v1/drafts":
            return httpx.Response(200, json=[{"id": "d1"}])
        if path == "/v1/drafts/d1/render":
            return httpx.Response(202, json={"id": "job9"})
        if path == "/v1/drafts/d1" and request.method == "DELETE":
            return httpx.Response(204)
        if path == "/v1/drafts/d1":
            return httpx.Response(200, json={"id": "d1", "title": "t"})
        if path == "/v1/account":
            return httpx.Response(200, json={"plan": "pro"})
        if path == "/ready":
            return httpx.Response(503, json={"status": "degraded", "redis": "down"})
        if path == "/v1/uploads":
            return httpx.Response(200, json=[{"id": "u1"}])
        if path == "/v1/uploads/u1":
            return httpx.Response(200, json={"id": "u1", "status": "deleted"})
        if path == "/v1/webhooks/secret" and request.method == "POST":
            return httpx.Response(201, json={"secret": "whsec_x", "created_at": "2026-11-06T12:00:00"})
        if path == "/v1/webhooks/secret":
            return httpx.Response(200, json={"configured": True, "created_at": "2026-11-01T10:00:00"})
        if path == "/v1/jobs/job1/webhook":
            return httpx.Response(200, json={"status": "delivered", "attempts": 1})
        if path == "/v1/channels/ch1/versions/2":
            return httpx.Response(200, json={"version": 2, "config": {"niche": "tides"}})
        if path == "/v1/channels/ch1/credential" and request.method == "PUT":
            return httpx.Response(200, json={"id": "ch1", "credential": {"connected": True}})
        if path == "/v1/channels/ch1/credential" and request.method == "DELETE":
            return httpx.Response(204)
        raise AssertionError(path)

    c = Client(ClientConfig("http://api", "sek"), http=_mock(handler))
    assert c.create_job("cats", idempotency_key="idem", template="calm") == {"id": "job1"}
    assert seen[0][:2] == ("POST", "/v1/jobs")
    assert seen[0][4]["idempotency-key"] == "idem"  # sent as a header, not a query parameter
    assert seen[0][3] == {"topic": "cats", "template": "calm"}
    assert c.create_job("dogs") == {"id": "job1"}
    assert "idempotency-key" not in seen[1][4] and seen[1][3] == {"topic": "dogs", "template": "bold"}
    assert c.export("job1", "square") == {"export": "e"}
    assert seen[-1][3] == {"preset": "square"}
    assert c.create_experiment("t", ["a", "b"]) == {"id": "exp1"}
    assert seen[-1][3] == {"topic": "t", "templates": ["a", "b"]}
    assert c.record_observation("exp1", variant="a", views=12) == {"ok": True}
    assert seen[-1][3] == {"variant": "a", "views": 12}
    assert c.experiment("exp1")["arms"] == []
    assert c.analytics(5) == {"rows": 3}
    assert seen[-1][2] == {"days": "5"}
    assert c.recommendation(7.5) == {"best": "bold"}
    assert seen[-1][2] == {"half_life_days": "7.5"}
    assert c.templates() == ["bold", "calm"]
    assert c.create_batch("b", ["x"], template="calm")["id"] == "b1"
    assert seen[-1][3] == {"name": "b", "topics": ["x"], "template": "calm"}
    assert c.batch("b1")["jobs"] == []
    assert c.job("job1")["id"] == "job1"
    assert c.jobs(limit=3) == [{"id": "job1"}]
    assert seen[-1][:3] == ("GET", "/v1/jobs", {"limit": "3"})
    assert c.cancel("job1")["status"] == "cancelled"
    assert seen[-1][:2] == ("POST", "/v1/jobs/job1/cancel")
    assert c.purge("job1")["purged_at"] == "2026-01-01T00:00:00"
    assert seen[-1][:4] == ("POST", "/v1/jobs/job1/purge", {}, {"confirm_downloaded": True})
    assert c.files("job1") == [{"name": "f.mp4"}]  # unwraps the "files" envelope
    assert c.keys() == [{"id": "k1", "current": True}]
    assert seen[-1][:2] == ("GET", "/v1/keys")
    assert c.create_key() == {"id": "k2", "api_key": "vs_new"}
    assert seen[-1][:2] == ("POST", "/v1/keys")
    assert c.revoke_key("k1")["active"] is False
    assert seen[-1][:3] == ("POST", "/v1/keys/k1/revoke", {})
    c.revoke_key("k1", confirm_self=True)
    assert seen[-1][:3] == ("POST", "/v1/keys/k1/revoke", {"confirm_self": "true"})
    assert c.rotate_key("k1") == {"id": "k3", "api_key": "vs_rotated", "active": True}
    assert seen[-1][:3] == ("POST", "/v1/keys/k1/rotate", {})
    assert c.get_font("f1") == {"id": "f1", "family": "Brand Sans"}
    assert seen[-1][:2] == ("GET", "/v1/caption-fonts/f1")
    assert c.account() == {"plan": "pro"}
    assert seen[-1][:2] == ("GET", "/v1/account")
    assert c.ready() == {"status": "degraded", "redis": "down"}  # a 503 still returns the per-dependency body
    assert seen[-1][:2] == ("GET", "/ready")
    assert c.create_draft("cats", style="story") == {"id": "d1"}
    assert seen[-1][:2] == ("POST", "/v1/drafts") and seen[-1][3] == {"topic": "cats", "style": "story"}
    assert c.create_draft("cats", script="Hi.")["id"] == "d1" and seen[-1][3] == {"topic": "cats", "script": "Hi."}
    assert c.drafts(limit=5) == [{"id": "d1"}]
    assert seen[-1][:3] == ("GET", "/v1/drafts", {"limit": "5"})
    assert c.draft("d1")["title"] == "t"
    assert seen[-1][:2] == ("GET", "/v1/drafts/d1")
    assert c.update_draft("d1", title="New") == {"id": "d1", "title": "t"}
    assert seen[-1][:2] == ("PATCH", "/v1/drafts/d1") and seen[-1][3] == {"title": "New"}
    assert c.delete_draft("d1") is None  # 204 has no body
    assert seen[-1][:2] == ("DELETE", "/v1/drafts/d1")
    assert c.render_draft("d1", template="calm", effects=False, voice=None) == {"id": "job9"}
    assert seen[-1][:2] == ("POST", "/v1/drafts/d1/render") and seen[-1][3] == {"template": "calm", "effects": False}
    assert c.uploads(limit=5) == [{"id": "u1"}]
    assert seen[-1][:3] == ("GET", "/v1/uploads", {"limit": "5"})
    assert c.delete_upload("u1")["status"] == "deleted"
    assert seen[-1][:2] == ("DELETE", "/v1/uploads/u1")
    assert c.create_webhook_secret()["secret"] == "whsec_x"
    assert seen[-1][:2] == ("POST", "/v1/webhooks/secret")
    assert c.webhook_secret() == {"configured": True, "created_at": "2026-11-01T10:00:00"}
    assert seen[-1][:2] == ("GET", "/v1/webhooks/secret")
    assert c.job_webhook("job1")["status"] == "delivered"
    assert seen[-1][:2] == ("GET", "/v1/jobs/job1/webhook")
    assert c.channel_version("ch1", 2) == {"version": 2, "config": {"niche": "tides"}}
    assert seen[-1][:2] == ("GET", "/v1/channels/ch1/versions/2")
    cred = {"client_id": "c", "client_secret": "s", "refresh_token": "r"}
    assert c.put_channel_credential("ch1", cred)["credential"] == {"connected": True}
    assert seen[-1][:2] == ("PUT", "/v1/channels/ch1/credential") and seen[-1][3] == cred
    assert c.delete_channel_credential("ch1") is None  # 204 has no body
    assert seen[-1][:2] == ("DELETE", "/v1/channels/ch1/credential")


def test_client_default_http_uses_base_url_and_auth():
    c = Client(ClientConfig("http://api", "key123"))
    try:
        assert c.http.base_url == "http://api"
        assert c.http.headers["Authorization"] == "Bearer key123"
        assert c.http.timeout.read == 30
    finally:
        c.http.close()


def _route_module_stream(monkeypatch, handler) -> list[dict]:
    """download() uses the module-level httpx.stream (not the authenticated client); route it to a mock."""
    seen: list[dict] = []
    raw = httpx.Client(transport=httpx.MockTransport(handler))

    def fake_stream(method, url, **kw):
        seen.append({"method": method, "url": url, **kw})
        return raw.stream(method, url, timeout=kw.get("timeout"))

    monkeypatch.setattr(client_mod.httpx, "stream", fake_stream)
    return seen


def test_download_streams_to_dest_and_no_auth_header(tmp_path, monkeypatch):
    requests = []

    def handler(request):
        requests.append(dict(request.headers))
        return httpx.Response(200, content=b"abc123")

    calls = _route_module_stream(monkeypatch, handler)
    dest = tmp_path / "d" / "video.mp4"
    c = Client(ClientConfig("http://api", "secret-key"), http=_mock(lambda r: httpx.Response(500)))
    out = c.download("http://files/x.mp4?sig=abc", dest)
    assert out == dest and dest.read_bytes() == b"abc123"
    assert not dest.with_suffix(dest.suffix + ".part").exists()
    assert "authorization" not in requests[0]  # signed URLs never receive the API key
    assert calls == [{"method": "GET", "url": "http://files/x.mp4?sig=abc", "timeout": 120}]


def test_download_error_status(tmp_path, monkeypatch):
    _route_module_stream(monkeypatch, lambda request: httpx.Response(403, text="denied"))
    c = Client(ClientConfig("http://api", "k"), http=_mock(lambda r: httpx.Response(500)))
    with pytest.raises(ClientError, match="download failed: HTTP 403"):
        c.download("http://files/x.mp4", tmp_path / "video.mp4")
    assert not (tmp_path / "video.mp4").exists()
    assert not (tmp_path / "video.mp4.part").exists()


# ---------------------------------------------------------------- tui


def test_progress_panel_failed_and_succeeded_and_queued():
    failed = tui.progress_panel(
        {"id": "f" * 12, "topic": "t", "status": "failed", "stage": "media", "progress": 0.4, "detail": "boom"},
        started=0.0,
        tick=0,
    )
    out = _render(failed)
    assert "✘" in out and "boom" in out and "failed" in out

    ok = tui.progress_panel({"id": "s" * 12, "topic": "t", "status": "succeeded", "progress": 1.0}, started=0.0, tick=3)
    assert _render(ok).count("✔") == len(tui.STAGES)

    queued = tui.progress_panel({"id": "q" * 12, "topic": "t", "status": "queued", "progress": 0}, started=0.0, tick=0)
    out_q = _render(queued)
    assert "waiting for a worker" in out_q and "ETA" not in out_q


def test_progress_panel_eta_and_unknown_stage():
    job = {"id": "e" * 12, "topic": "top", "status": "running", "stage": "nope", "progress": 0.5}
    out = _render(tui.progress_panel(job, started=0.0, tick=2))
    assert "ETA" in out and "50%" in out


def test_batch_table():
    batch = {
        "name": "b",
        "progress": 0.5,
        "jobs": [
            {"topic": "t1", "status": "succeeded", "progress": 1.0, "detail": ""},
            {"topic": "t2", "status": "failed", "progress": 0.5, "detail": "x"},
            {"topic": "t3", "status": "weird", "progress": None},
        ],
    }
    out = _render(tui.batch_table(batch, started=0.0))
    for s in ("t1", "t2", "t3", "succeeded", "failed", "weird"):
        assert s in out
    assert "Batch b" in out


def test_summary_table():
    result = {
        "title": "My Vid",
        "width": 1280,
        "height": 720,
        "duration_ms": 2500,
        "video_codec": "h264",
        "audio_codec": "aac",
        "scenes": 4,
        "captions": 8,
        "size_bytes": 2_500_000,
        "sha256": "abcdef0123456789zz",
    }
    out = _render(tui.summary_table(result, {"mp4": "/tmp/x.mp4"}))  # noqa: S108
    assert "My Vid" in out and "1280×720" in out and "2.5 s" in out
    assert "h264 / aac" in out and "abcdef0123456789…" in out and "/tmp/x.mp4" in out  # noqa: S108


def test_storyboard_and_contact_sheet(tmp_path):
    frames = []
    for i, color in enumerate([(255, 0, 0), (0, 255, 0), (0, 0, 255)]):
        p = tmp_path / f"f{i}.png"
        Image.new("RGB", (60, 40), color).save(p)
        frames.append(p)
    out = _render(tui.storyboard(frames, ["one", "two", "three"], cols=8))
    assert "one" in out and "three"[:8] in out
    dest = tmp_path / "sheet.png"
    tui.contact_sheet(frames, dest)
    img = Image.open(dest)
    assert img.size == (60 * 3 + 8 * 4, 40 + 16)


def test_timeline_strip_single_scene_fills_width_and_clamps_captions():
    tl = {
        "duration_ms": 1000,
        "items": [
            {"type": "visual", "start_ms": 0, "duration_ms": 200},
            {"type": "caption", "start_ms": 990, "duration_ms": 100},
            {"type": "caption", "start_ms": 400, "duration_ms": 10},
        ],
    }
    strip = tui.timeline_strip(tl, width=10)
    scene_line = strip.renderables[0].plain
    # "1" label plus 9 spaces of padding fill the whole strip width
    assert len(scene_line) == 10 + len("scenes   ")
    out = _render(strip)
    assert "│" in out  # both captions rendered (second clamped inside width)


def test_extract_frames_and_waveform_without_ffmpeg(tmp_path, monkeypatch):
    monkeypatch.setattr(tui.shutil, "which", lambda name: None)
    assert tui.extract_frames(tmp_path / "v.mp4", [0.0], tmp_path / "fr") == []
    assert tui.waveform(tmp_path / "v.mp4") is None


def test_extract_frames_and_waveform_with_fake_ffmpeg(tmp_path, monkeypatch):
    monkeypatch.setattr(tui.shutil, "which", lambda name: "/usr/bin/ffmpeg")
    calls = []

    def fake_run(args, **kw):
        calls.append(args)
        dest = args[args.index(str(tmp_path / "fr")) + 1] if False else args[-1]
        if str(dest).endswith(".png"):
            Image.new("RGB", (30, 20), (1, 2, 3)).save(dest)
        elif kw.get("capture_output"):

            class R:
                stdout = array.array("h", [0, 1000, -2000, 500] * 20).tobytes()

            return R()
        return None

    monkeypatch.setattr(tui.subprocess, "run", fake_run)
    frames = tui.extract_frames(tmp_path / "v.mp4", [0.5, 2.0], tmp_path / "fr")
    assert len(frames) == 2 and frames[0].exists()
    assert calls[0][calls[0].index("-ss") + 1] == "0.500"
    wave = tui.waveform(tmp_path / "v.mp4", width=8)
    assert wave.plain.startswith("audio    ")
    assert all(ch in tui.SPARK for ch in wave.plain[len("audio    ") :].strip())


def test_waveform_empty_audio_returns_none(tmp_path, monkeypatch):
    monkeypatch.setattr(tui.shutil, "which", lambda name: "/usr/bin/ffmpeg")

    class R:
        stdout = b""

    monkeypatch.setattr(tui.subprocess, "run", lambda a, **k: R())
    assert tui.waveform(tmp_path / "v.mp4") is None


def test_fmt_s():
    assert tui._fmt_s(-5) == "0:00" and tui._fmt_s(65) == "1:05"


def test_client_publication_endpoints():
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path, dict(request.url.params), json.loads(request.content or b"{}")))
        listing = request.url.path == "/v1/publications" and request.method == "GET"
        return httpx.Response(200, json=[] if listing else {})

    c = Client(ClientConfig("http://api", "sek"), http=_mock(handler))
    assert c.publications() == []
    assert seen[-1][:3] == ("GET", "/v1/publications", {"limit": "100"})
    c.publications(channel_id="ch1", state="approved", limit=5)
    assert seen[-1][2] == {"channel_id": "ch1", "state": "approved", "limit": "5"}
    c.publication("p1")
    assert seen[-1][:2] == ("GET", "/v1/publications/p1")
    c.create_publication({"job_id": "j1"})
    assert seen[-1][0::3] == ("POST", {"job_id": "j1"}) and seen[-1][1] == "/v1/publications"
    c.update_publication("p1", {"publish_at": None})
    assert seen[-1][:2] == ("PATCH", "/v1/publications/p1") and seen[-1][3] == {"publish_at": None}
    c.publication_action("p1", "approve", {"metadata_version": 2, "artifact_sha256": "a" * 64})
    assert seen[-1][:2] == ("POST", "/v1/publications/p1/approve") and seen[-1][3]["metadata_version"] == 2
    c.publication_action("p1", "submit")
    assert seen[-1][:2] == ("POST", "/v1/publications/p1/submit")
    assert c.publication_action("p1", "submit") == {}
