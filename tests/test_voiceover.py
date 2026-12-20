"""Bring-your-own voiceover (VS-11-004): audio uploads, voiceover jobs, Whisper-timed captions and music ducking."""

import json
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

from video_studio import voiceover as vo
from video_studio.align import Word
from video_studio.config import Settings
from video_studio.ingest import UploadRejected, sniff_audio, validate_audio_probe
from video_studio.providers.base import ProviderError
from video_studio.render import RenderError

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")


def _ff(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def make_audio(path: Path, pattern: list[tuple[float, float]], db: float = -12.0, freq: int = 1000) -> Path:
    """Audio of (seconds, tone on?) segments: a sine at `freq` and `db` dBFS where on, digital silence elsewhere.
    The container follows the suffix (.wav, .mp3, .m4a)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    total = sum(s for s, _ in pattern)
    expr, t = [], 0.0
    for seconds, on in pattern:
        if on:
            expr.append(f"between(t,{t:.3f},{t + seconds:.3f})")
        t += seconds
    gate = "+".join(expr) or "0"
    amp = 10 ** (db / 20)
    codec = {".wav": ["-c:a", "pcm_s16le"], ".mp3": ["-c:a", "libmp3lame"], ".m4a": ["-c:a", "aac"]}[path.suffix]
    _ff(
        "-f", "lavfi", "-i", f"aevalsrc=exprs='{amp:.6f}*sin(2*PI*{freq}*t)*({gate})':s=44100:d={total}",
        "-ac", "1", *codec, str(path),
    )  # fmt: skip
    return path


def make_speech(path: Path, text: str) -> Path:
    """Real speech from espeak-ng, converted to the suffix's container."""
    if not shutil.which("espeak-ng"):
        pytest.skip("espeak-ng not installed")
    wav = path.with_suffix(".src.wav")
    subprocess.run(["espeak-ng", "-w", str(wav), text], check=True)
    _ff("-i", str(wav), "-ac", "1", str(path))
    return path


def _voiceover(path: Path, container: str = "wav") -> vo.Voiceover:
    from video_studio.ingest import ffprobe

    ms = round(float(ffprobe(path)["format"]["duration"]) * 1000)
    return vo.Voiceover("u1", path, container, ms, "0" * 64)


def _rms(wav: Path, start_s: float = 0, dur_s: float | None = None) -> float:
    import wave

    import numpy as np

    with wave.open(str(wav)) as w:
        rate = w.getframerate()
        w.setpos(int(start_s * rate))
        n = int((dur_s or w.getnframes() / rate) * rate)
        pcm = np.frombuffer(w.readframes(n), dtype="<i2").astype(np.float64) / 32768
    return float(np.sqrt(np.mean(pcm**2))) if pcm.size else 0.0


W = Word


# --- upload checks -----------------------------------------------------------------------------------------------


@needs_ffmpeg
@pytest.mark.parametrize(("suffix", "family"), [(".wav", "wav"), (".mp3", "mp3"), (".m4a", "isobmff")])
def test_audio_uploads_sniff_and_probe(tmp_path, suffix, family):
    from video_studio.ingest import AUDIO_FAMILY_DEMUXERS, ffprobe

    f = make_audio(tmp_path / f"v{suffix}", [(2.0, True)])
    assert sniff_audio(f) == family
    info = validate_audio_probe(ffprobe(f, demuxer=AUDIO_FAMILY_DEMUXERS[family]), 60, family)
    assert info.container == AUDIO_FAMILY_DEMUXERS[family] and 1900 <= info.duration_ms <= 2200


def test_sniff_audio_rejects_other_bytes(tmp_path):
    junk = tmp_path / "x.wav"
    junk.write_bytes(b"#EXTM3U\nhttp://169.254.169.254/\n")
    with pytest.raises(UploadRejected, match="not a WAV, MP3, M4A or native FLAC audio file"):
        sniff_audio(junk)


def _probe(fmt="wav", codec="pcm_s16le", duration="5.0", extra=(), rate="44100", channels=1):
    audio = {"codec_type": "audio", "codec_name": codec, "sample_rate": rate, "channels": channels}
    return {"format": {"format_name": fmt, "duration": duration}, "streams": [audio, *extra]}


@pytest.mark.parametrize(
    ("probe", "family", "match"),
    [
        (_probe(fmt="matroska,webm"), "wav", "unsupported audio container"),
        (_probe(fmt="mp3", codec="mp3"), "wav", "do not match"),
        (_probe(extra=[{"codec_type": "video", "codec_name": "h264"}]), "wav", "video track"),
        (_probe(codec="opus"), "wav", "unsupported audio codec"),
        (_probe(duration="0.4"), "wav", "shorter than one second"),
        (_probe(duration="61"), "wav", "up to 60 s"),
        (_probe(duration="x"), "wav", "no readable duration"),
        (_probe(rate="4000"), "wav", "sample rate"),
        ({"format": {"format_name": "wav", "duration": "3"}, "streams": []}, "wav", "no audio track"),
    ],
)
def test_audio_probe_rejections(probe, family, match):
    with pytest.raises(UploadRejected, match=match):
        validate_audio_probe(probe, 60, family)


def test_mp3_cover_art_is_not_a_video_track():
    art = {"codec_type": "video", "codec_name": "mjpeg", "disposition": {"attached_pic": 1}}
    info = validate_audio_probe(_probe(fmt="mp3", codec="mp3", extra=[art]), 60, "mp3")
    assert info.container == "mp3"


# --- words -> script -----------------------------------------------------------------------------------------------


def test_sentences_split_at_punctuation_pauses_and_length():
    words = [W("Tides", 0, 300), W("rise.", 300, 600), W("The", 700, 800), W("moon", 800, 1000)]
    words += [W("pulls", 2100, 2300), W("water!", 2300, 2600)]  # 1100 ms pause before "pulls"
    groups = vo.sentences(words)
    assert [" ".join(w.text for w in g) for g in groups] == ["Tides rise.", "The moon", "pulls water!"]
    many = [W(f"w{i}", i * 100, i * 100 + 90) for i in range(65)]
    assert [len(g) for g in vo.sentences(many)] == [30, 30, 5]


def test_script_from_words_spans_pauses_and_search_terms():
    words = [W("Tides", 200, 500), W("rise.", 500, 900), W("Oceans", 1200, 1700), W("breathe.", 1700, 2300)]
    script, spans = vo.script_from_words("How tides work", words, 3500)
    assert script.sentences == ["Tides rise.", "Oceans breathe."]
    assert spans == [(200, 700), (1200, 1100)]
    assert script.pauses() == [0, 1200]  # silence after the last word keeps the narration as long as the file
    assert script.title == "How tides work" and script.scene_of() == [0, 1]
    assert script.search_terms == ["tides rise", "breathe oceans"]
    assert vo.search_term("It is so.", "fallback") == "fallback"


def test_script_needs_speech_and_caps_scene_count():
    with pytest.raises(ProviderError, match="no speech"):
        vo.script_from_words("t", [], 1000)
    words = [W(f"w{i}.", i * 100, i * 100 + 50) for i in range(100)]
    script, spans = vo.script_from_words("t", words, 10_000)
    assert len(script.sentences) == vo.MAX_SENTENCES
    assert sum(len(s.split()) for s in script.sentences) == 100
    assert all(a[0] + a[1] <= b[0] for a, b in zip(spans, spans[1:], strict=False))


# --- decoding and loudness ---------------------------------------------------------------------------------------


@needs_ffmpeg
@pytest.mark.parametrize("suffix", [".wav", ".mp3", ".m4a"])
def test_prepare_normalises_a_quiet_recording_into_the_narration_format(tmp_path, suffix):
    import wave

    from video_studio.ingest import AUDIO_FAMILY_DEMUXERS

    src = make_audio(tmp_path / f"quiet{suffix}", [(3.0, True)], db=-45)
    family = {".wav": "wav", ".mp3": "mp3", ".m4a": "isobmff"}[suffix]
    out = vo.prepare(_voiceover(src, AUDIO_FAMILY_DEMUXERS[family]), tmp_path / "audio" / "narration.wav")
    with wave.open(str(out)) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (22050, 1, 2)
    # -45 dBFS is under the music sidechain threshold (0.02, about -34 dBFS): normalised, it is well above it.
    if suffix == ".wav":
        assert _rms(src, 0.5, 2) < 0.02
    assert _rms(out, 0.5, 2) > 0.05


@needs_ffmpeg
def test_prepare_refuses_audio_that_does_not_match_its_probed_length(tmp_path):
    src = make_audio(tmp_path / "v.wav", [(3.0, True)])
    with pytest.raises(RenderError, match="mislabelled"):
        vo.prepare(vo.Voiceover("u", src, "wav", 8000, "0" * 64), tmp_path / "n.wav")


@needs_ffmpeg
def test_prepare_reads_only_with_the_forced_demuxer(tmp_path):
    src = make_audio(tmp_path / "v.mp3", [(2.0, True)])
    with pytest.raises(RenderError, match="could not be decoded"):
        vo.prepare(vo.Voiceover("u", src, "wav", 2000, "0" * 64), tmp_path / "n.wav")


def test_whisper_missing_is_a_clear_error(monkeypatch):
    monkeypatch.setattr(vo, "asr_available", lambda: False)
    with pytest.raises(ProviderError, match="asr extra"):
        vo.whisper_transcribe(Settings(), 1000)


# --- pipeline -------------------------------------------------------------------------------------------------------


def _providers():
    from video_studio.pipeline import Providers
    from video_studio.providers.offline import DeterministicScriptProvider, EspeakTTS, ProceduralMediaProvider

    class NoTTS(EspeakTTS):
        def synthesize(self, text, out_path):
            raise AssertionError("a voiceover job must not run text-to-speech")

    return Providers(DeterministicScriptProvider(), ProceduralMediaProvider(), NoTTS())


# Words of a fake recognition for a 2 s tone / 1 s silence / 2.5 s tone / 1.5 s silence recording.
TONE_PATTERN = [(2.0, True), (1.0, False), (2.5, True), (1.5, False)]
TONE_WORDS = [W("Tides", 100, 700), W("rise", 700, 1300), W("tonight.", 1300, 1900)]
TONE_WORDS += [W("Oceans", 3100, 3900), W("breathe", 3900, 4700), W("slowly.", 4700, 5400)]


@needs_ffmpeg
@pytest.mark.render
def test_pipeline_narrates_with_the_voiceover_and_times_captions_from_its_words(tmp_path):
    from video_studio.pipeline import run_pipeline
    from video_studio.render import probe
    from video_studio.timeline import Timeline

    src = make_audio(tmp_path / "vo.mp3", TONE_PATTERN, db=-30)
    job = tmp_path / "job"
    summary = run_pipeline(
        "How tides work",
        job,
        _providers(),
        Settings(),
        voiceover=_voiceover(src, "mp3"),
        transcribe=lambda wav: TONE_WORDS,
    )
    script = json.loads((job / "script.json").read_text())
    assert script["provider"] == "voiceover"
    assert script["sentences"] == ["Tides rise tonight.", "Oceans breathe slowly."]
    narr = json.loads((job / "narration.json").read_text())
    assert (narr["engine"], narr["source"], narr["upload_id"]) == ("voiceover", "upload", "u1")
    tl = Timeline.model_validate_json((job / "timeline.json").read_text())
    prov = tl.asset("narration").provenance
    assert (prov.source, prov.license, prov.engine, prov.upload_id) == ("upload", "user-supplied", "voiceover", "u1")
    # Scenes follow the sentences: the second visual starts where the second sentence starts speaking.
    assert [v.start_ms for v in tl.visuals()] == [0, 3100]
    # Captions are the recognised words at their recognised times (bold: 4 words per caption).
    caps = [(c.text, c.start_ms) for c in tl.captions()]
    assert caps == [("Tides rise tonight.", 100), ("Oceans breathe slowly.", 3100)]
    audio_ms = narr["spans"][-1][0] + narr["spans"][-1][1] + script["pauses_ms"][-1]
    assert abs(audio_ms - 7000) <= 60 and tl.duration_ms == audio_ms + 500
    meta = probe(job / "output.mp4")
    v = next(s for s in meta["streams"] if s["codec_type"] == "video")
    a = next(s for s in meta["streams"] if s["codec_type"] == "audio")
    assert (v["codec_name"], v["width"], v["height"], a["codec_name"]) == ("h264", 1080, 1920, "aac")
    assert abs(float(meta["format"]["duration"]) * 1000 - tl.duration_ms) <= 150
    assert summary["captions"] == 2
    # A retry resumes: nothing is transcribed again.
    (job / "output.mp4").unlink()
    run_pipeline("How tides work", job, _providers(), Settings(), voiceover=_voiceover(src, "mp3"), transcribe=None)


def _band_db(mp4: Path, start: float, dur: float, freq: int) -> float:
    """Level (dB RMS) of a narrow band around `freq` in a window of the output's audio."""
    out = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-ss", f"{start}", "-t", f"{dur}", "-i", str(mp4), "-af",
         f"bandpass=f={freq}:width_type=q:w=8,bandpass=f={freq}:width_type=q:w=8,astats=metadata=0", "-f", "null",
         "-"],
        capture_output=True, text=True, check=True,
    ).stderr  # fmt: skip
    line = next(ln for ln in out.splitlines() if "RMS level dB" in ln)
    return float(line.rsplit(":", 1)[1])


@needs_ffmpeg
@pytest.mark.render
def test_music_ducks_under_a_quiet_voiceover(effects_pack, tmp_path):
    """The music bed (a 220 Hz tone in the test pack) must drop while the voiceover speaks and come back in its
    pauses, even for a recording at -45 dBFS, which is below the ducking threshold until it is normalised."""
    from video_studio.effects import EffectsSpec
    from video_studio.pipeline import run_pipeline
    from video_studio.templates import TEMPLATES
    from video_studio.timeline import Timeline

    pack, manifest = effects_pack
    music = next(a["id"] for a in manifest["assets"] if a["kind"] == "music")
    tpl = TEMPLATES["bold"].model_copy(
        update={"id": "duck-test", "effects": EffectsSpec(music=[music], music_gain_db=-12.0)}
    )
    src = make_audio(tmp_path / "quiet.wav", TONE_PATTERN, db=-45, freq=1000)
    job = tmp_path / "job"
    run_pipeline(
        "How tides work",
        job,
        _providers(),
        Settings(effects_dir=pack),
        template=tpl,
        voiceover=_voiceover(src),
        transcribe=lambda wav: TONE_WORDS,
    )
    tl = Timeline.model_validate_json((job / "timeline.json").read_text())
    assert tl.effects is not None and tl.effects.music is not None and tl.effects.music.duck
    assert "sidechaincompress" in (job / "work" / "filters.txt").read_text()
    out = job / "output.mp4"
    speaking = _band_db(out, 0.6, 1.0, 220)  # voiceover tone on
    pause = _band_db(out, 2.3, 0.5, 220)  # voiceover silent (2.0-3.0 s), after the 350 ms release
    assert pause - speaking >= 6, (speaking, pause)
    assert _band_db(out, 0.6, 1.0, 1000) > _band_db(out, 2.3, 0.5, 1000) + 20  # the voiceover itself is audible


@needs_ffmpeg
@pytest.mark.render
def test_medical_voiceover_is_refused(tmp_path):
    from video_studio.pipeline import run_pipeline

    src = make_audio(tmp_path / "vo.wav", [(2.0, True)])
    words = [W("Take", 100, 300), W("semaglutide", 300, 900), W("daily.", 900, 1500)]
    with pytest.raises(ProviderError, match="not fact-checked"):
        run_pipeline("Weight loss", tmp_path / "j", _providers(), Settings(), voiceover=_voiceover(src),
                     transcribe=lambda wav: words)  # fmt: skip
    ok = run_pipeline(
        "Weight loss",
        tmp_path / "k",
        _providers(),
        Settings(research="off"),
        voiceover=_voiceover(src),
        transcribe=lambda wav: words,
    )
    assert ok["captions"] >= 1


# --- API ------------------------------------------------------------------------------------------------------------


def _upload(client, h, data: bytes, name: str) -> dict:
    r = client.post("/v1/uploads", json={"filename": name, "size_bytes": len(data)}, headers=h)
    assert r.status_code == 201, r.text
    up = r.json()
    for off in range(0, len(data), up["chunk_size"]):
        chunk = data[off : off + up["chunk_size"]]
        assert client.patch(
            f"/v1/uploads/{up['id']}", content=chunk, headers={**h, "Upload-Offset": str(off)}
        ).is_success
    client.post(f"/v1/uploads/{up['id']}/complete", headers=h)
    return client.get(f"/v1/uploads/{up['id']}", headers=h).json()


@pytest.fixture
def audio(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    return make_audio(tmp_path / "Narration take 2.mp3", TONE_PATTERN, db=-20).read_bytes()


@pytest.fixture
def no_enqueue(monkeypatch):
    calls = []
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: calls.append(job_id))
    return calls


@pytest.mark.db
def test_audio_upload_is_a_ready_voiceover(client, make_tenant, audio):
    _, h = make_tenant("vo-up", plan="pro")
    up = _upload(client, h, audio, "Narration take 2.mp3")
    assert up["status"] == "ready", up
    assert up["kind"] == "audio" and up["width"] is None and up["height"] is None
    assert 6900 <= up["duration_ms"] <= 7200
    assert up["max_duration_s"] == 600  # pro: the video cap (600 s) is below the upload cap (900 s)
    assert up["max_bytes"] == 150 * 1024 * 1024


@pytest.mark.db
def test_audio_upload_rejections(client, make_tenant, tmp_path):
    _, h = make_tenant("vo-bad", plan="free")
    big = client.post("/v1/uploads", json={"filename": "a.wav", "size_bytes": 151 * 1024 * 1024}, headers=h)
    assert big.status_code == 413 and "voiceover files are at most 150 MB" in big.text
    assert client.post("/v1/uploads", json={"filename": "a.ogg", "size_bytes": 10}, headers=h).status_code == 415
    junk = b"#EXTM3U\nhttp://169.254.169.254/latest/meta-data\n"
    r = client.post("/v1/uploads", json={"filename": "evil.wav", "size_bytes": len(junk)}, headers=h).json()
    client.patch(f"/v1/uploads/{r['id']}", content=junk, headers={**h, "Upload-Offset": "0"})
    done = client.post(f"/v1/uploads/{r['id']}/complete", headers=h)
    assert done.status_code == 422 and "not a WAV" in done.text
    if shutil.which("ffmpeg"):
        from tests.upload_fixtures import make_video

        video = make_video(tmp_path / "clip.mp4", 2.0).read_bytes()
        disguised = _upload(client, h, video, "clip.m4a")  # an MP4 video renamed to .m4a
        assert disguised["status"] == "rejected" and "video track" in disguised["error"]
        # free plan: voiceovers are capped at the 60 s video length, not the 120 s upload length
        long = make_audio(tmp_path / "long.wav", [(61.0, True)], db=-30).read_bytes()
        too_long = _upload(client, h, long, "long.wav")
        assert too_long["status"] == "rejected" and "up to 60 s" in too_long["error"]


@pytest.mark.db
def test_voiceover_job_validation_and_isolation(client, make_tenant, audio, tmp_path, no_enqueue, monkeypatch):
    _, h = make_tenant("vo-job")
    _, other = make_tenant("vo-other")
    up = _upload(client, h, audio, "take.mp3")
    body = {"topic": "How tides work", "voiceover_upload_id": up["id"]}

    def post(extra=None, headers=h):
        return client.post("/v1/jobs", json={**body, **(extra or {})}, headers=headers)

    assert post({"script": "Tides rise and fall every day."}).status_code == 422
    assert post({"voice": "af_heart"}).status_code == 422
    assert post({"speed": 1.1}).status_code == 422
    vo_as_source = client.post("/v1/jobs", json={"source_upload_id": up["id"]}, headers=h)
    assert vo_as_source.status_code == 422 and "voiceover_upload_id" in vo_as_source.text
    assert client.post("/v1/jobs", json={"voiceover_upload_id": up["id"]}, headers=h).status_code == 422  # no topic
    # Another tenant's key, an unknown id: 404, as for every upload.
    assert post(headers=other).status_code == 404
    assert post({"voiceover_upload_id": str(uuid.uuid4())}).status_code == 404
    from tests.upload_fixtures import make_video

    vid = _upload(client, h, make_video(tmp_path / "v.mp4", 2.0).read_bytes(), "v.mp4")
    video_vo = post({"voiceover_upload_id": vid["id"]})
    assert video_vo.status_code == 422 and "is a video" in video_vo.text
    pending = client.post("/v1/uploads", json={"filename": "p.wav", "size_bytes": 100}, headers=h).json()
    assert post({"voiceover_upload_id": pending["id"]}).status_code == 409
    monkeypatch.setattr(vo, "asr_available", lambda: False)
    no_asr = post()
    assert no_asr.status_code == 422 and "asr extra" in no_asr.text
    monkeypatch.setattr(vo, "asr_available", lambda: True)

    ok = post(headers={**h, "Idempotency-Key": "vo-1"})
    assert ok.status_code == 202, ok.text
    assert ok.json()["options"] == {"voiceover_upload_id": up["id"]}
    assert client.get(f"/v1/jobs/{ok.json()['id']}", headers=other).status_code == 404
    assert post(headers={**h, "Idempotency-Key": "vo-1"}).json()["id"] == ok.json()["id"]
    second = _upload(client, h, audio, "take2.mp3")
    clash = post({"voiceover_upload_id": second["id"]}, headers={**h, "Idempotency-Key": "vo-1"})
    assert clash.status_code == 409 and "voiceover_upload_id" in clash.text
    plain = client.post("/v1/jobs", json={"topic": "How tides work"}, headers={**h, "Idempotency-Key": "vo-1"})
    assert plain.status_code == 409
    # The voiceover cannot be deleted (or expire) while its job is queued.
    assert client.delete(f"/v1/uploads/{up['id']}", headers=h).status_code == 409
    client.post(f"/v1/jobs/{ok.json()['id']}/cancel", headers=h)
    assert client.delete(f"/v1/uploads/{up['id']}", headers=h).status_code == 200


@pytest.mark.db
def test_voiceover_too_long_for_the_plan_with_the_templates_hold(client, make_tenant, tmp_path, no_enqueue):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    _, h = make_tenant("vo-long", plan="free")
    data = make_audio(tmp_path / "l.wav", [(59.7, True)], db=-30).read_bytes()
    up = _upload(client, h, data, "l.wav")
    assert up["status"] == "ready"
    r = client.post("/v1/jobs", json={"topic": "Long one", "voiceover_upload_id": up["id"]}, headers=h)
    assert r.status_code == 422 and "60 s limit" in r.text


@pytest.mark.db
def test_expiry_sweep_keeps_a_voiceover_in_use(client, make_tenant, audio, data_dir, no_enqueue):
    from datetime import timedelta

    from sqlalchemy import update

    from video_studio.config import get_settings
    from video_studio.db import Upload, session_scope, utcnow
    from video_studio.ingest import expire_uploads

    tenant_id, h = make_tenant("vo-ttl")
    used, unused = _upload(client, h, audio, "a.mp3"), _upload(client, h, audio, "b.mp3")
    assert client.post("/v1/jobs", json={"topic": "Tides", "voiceover_upload_id": used["id"]}, headers=h).is_success
    with session_scope() as db:
        db.execute(update(Upload).where(Upload.tenant_id == uuid.UUID(tenant_id)).values(
            completed_at=utcnow() - timedelta(days=8)))  # fmt: skip
    with session_scope() as db:
        assert expire_uploads(db, get_settings(), uuid.UUID(tenant_id)) == 1
    assert client.get(f"/v1/uploads/{used['id']}", headers=h).json()["status"] == "ready"
    assert client.get(f"/v1/uploads/{unused['id']}", headers=h).json()["status"] == "deleted"


@pytest.mark.db
@pytest.mark.render
def test_voiceover_job_end_to_end_then_purge(client, make_tenant, audio, data_dir, monkeypatch):
    monkeypatch.setattr(vo, "whisper_transcribe", lambda settings, ms: lambda wav: TONE_WORDS)
    tenant_id, h = make_tenant("vo-e2e")
    up = _upload(client, h, audio, "Narration take 2.mp3")
    r = client.post(
        "/v1/jobs", json={"topic": "How tides work", "template": "vintage-film", "voiceover_upload_id": up["id"]},
        headers=h,
    )  # fmt: skip
    assert r.status_code == 202, r.text
    job = client.get(f"/v1/jobs/{r.json()['id']}", headers=h).json()
    assert job["status"] == "succeeded", job["error"]
    assert job["result"]["captions"] == 2 and job["result"]["scenes"] == 2
    files = client.get(f"/v1/jobs/{job['id']}/files", headers=h).json()["files"]
    srt = client.get(files["captions.srt"].replace("http://testserver", "")).text
    assert "Tides rise tonight." in srt and "Oceans breathe slowly." in srt
    src = data_dir / "tenants" / tenant_id / "uploads" / up["id"] / "source"
    assert src.exists()
    assert client.post(f"/v1/jobs/{job['id']}/purge", json={"confirm_downloaded": True}, headers=h).status_code == 200
    assert not src.exists()
    assert client.get(f"/v1/uploads/{up['id']}", headers=h).json()["status"] == "deleted"


@pytest.mark.db
def test_voiceover_job_fails_cleanly_when_the_upload_is_gone(client, make_tenant, audio, data_dir, monkeypatch):
    tenant_id, h = make_tenant("vo-gone")
    up = _upload(client, h, audio, "a.mp3")
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)
    r = client.post("/v1/jobs", json={"topic": "Tides", "voiceover_upload_id": up["id"]}, headers=h)
    (data_dir / "tenants" / tenant_id / "uploads" / up["id"] / "source").unlink()
    from video_studio.config import get_settings
    from video_studio.jobs import execute

    assert execute(uuid.UUID(r.json()["id"]), get_settings(), _providers(), final_attempt=True).value == "failed"
    job = client.get(f"/v1/jobs/{r.json()['id']}", headers=h).json()
    assert job["error"] == "the voiceover file is missing"


# --- CLI ------------------------------------------------------------------------------------------------------------


class _Created(Exception):
    pass


class _FakeClient:
    def __init__(self, upload_result):
        self.upload_result, self.uploaded, self.created = upload_result, [], None

    def upload(self, path, on_progress=None):
        self.uploaded.append(path.name)
        return self.upload_result

    def create_job(self, topic, key=None, template="bold", **extra):
        self.created = (topic, template, extra)
        raise _Created


def test_cli_make_voiceover_uploads_then_creates_the_job(monkeypatch, tmp_path):
    from video_studio import cli

    take = tmp_path / "take2.mp3"
    take.write_bytes(b"ID3")
    fake = _FakeClient({"id": "vo-1", "status": "ready", "duration_ms": 7000})
    monkeypatch.setattr(cli, "_client", lambda: fake)
    with pytest.raises(_Created):
        cli.main(["make", "How tides work", "--voiceover", str(take), "--template", "cinematic"])
    assert fake.uploaded == ["take2.mp3"]
    assert fake.created == ("How tides work", "cinematic", {"voiceover_upload_id": "vo-1"})


@pytest.mark.parametrize(
    ("name", "result", "match"),
    [
        ("talk.mp4", {}, r"is a \.wav, \.mp3, \.m4a or \.flac file"),
        ("missing.wav", None, "voiceover not found"),
        ("take.wav", {"id": "x", "status": "rejected", "error": "no audio track found"}, "no audio track"),
    ],
)
def test_cli_make_voiceover_refusals(monkeypatch, tmp_path, name, result, match):
    from video_studio import cli

    path = tmp_path / name
    if result is not None:
        path.write_bytes(b"x")
    fake = _FakeClient(result)
    monkeypatch.setattr(cli, "_client", lambda: fake)
    with pytest.raises(SystemExit, match=match):
        cli.main(["make", "Tides", "--voiceover", str(path)])
    assert fake.created is None


def test_client_sends_voiceover_upload_id():
    import httpx

    from video_studio.client import Client, ClientConfig

    seen = {}

    def handler(request):
        seen.update(json.loads(request.content))
        return httpx.Response(202, json={"id": "j"})

    http = httpx.Client(base_url="http://x", transport=httpx.MockTransport(handler))
    c = Client(ClientConfig(url="http://x", api_key="k"), http)
    c.create_job("Tides", voiceover_upload_id="vo-1")
    assert seen == {"topic": "Tides", "template": "bold", "voiceover_upload_id": "vo-1"}
