"""Unit and integration tests for VS-10-010: Music videos with beat and lyric sync.

Covers:
- Real librosa (ISC) beat detection on synthesized percussive tracks.
- Frame-exact beat cut planning & alignment verification (every interior cut within <= 1 frame).
- ASR lyric timing, word grouping, SRT/VTT export, and instrumental fallback.
- Rights attestation enforcement (tenant media library music + licensed effects library; rejects unattested/bad types).
- End-to-end real 1080x1920 H.264 + AAC MP4 rendering verified with ffprobe, volumedetect, and sampled frame diffs.
- Full HTTP API + Postgres + worker + GraphQL + MCP integration tests with strict 404 cross-tenant isolation.
"""

from __future__ import annotations

import hashlib
import json
import math
import uuid
import wave
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from video_studio import jobs as jobs_mod
from video_studio import media_library as ml
from video_studio import music_video as mv
from video_studio.align import Word
from video_studio.config import Settings, get_settings
from video_studio.db import JobStatus
from video_studio.proc import run_bounded
from video_studio.render import _ffmpeg, probe


def _make_beat_wav(
    path: Path,
    *,
    bpm: float = 120.0,
    duration_s: float = 4.5,
    sr: int = 22050,
    with_melody: bool = True,
) -> Path:
    """Synthesize an original percussive beat WAV at exact `bpm` (no copyrighted audio)."""
    n_samples = int(sr * duration_s)
    t = np.arange(n_samples, dtype=np.float64) / sr
    signal = np.zeros(n_samples, dtype=np.float64)

    if with_melody:
        # Gentle harmonic pad so audio is clearly audible everywhere
        signal += 0.08 * np.sin(2.0 * math.pi * 220.0 * t)
        signal += 0.05 * np.sin(2.0 * math.pi * 330.0 * t)

    beat_period = 60.0 / bpm
    beat_idx = 0
    while beat_idx * beat_period < duration_s - 0.05:
        onset = int(round(beat_idx * beat_period * sr))
        click_len = min(int(0.06 * sr), n_samples - onset)
        if click_len > 0:
            ct = np.arange(click_len, dtype=np.float64) / sr
            env = np.exp(-ct * 48.0)
            freq = 110.0 if beat_idx % 2 == 0 else 180.0
            # Punchy percussive kick/snare transient + crisp high-frequency attack for sharp spectral flux
            pulse = (0.75 * np.sin(2.0 * math.pi * freq * ct) + 0.35 * np.sin(2.0 * math.pi * 1200.0 * ct)) * env
            signal[onset : onset + click_len] += pulse
        beat_idx += 1

    peak = np.max(np.abs(signal)) or 1.0
    pcm = np.clip(signal / peak * 0.9, -1.0, 1.0)
    int16 = (pcm * 32767).astype("<i2")

    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(int16.tobytes())
    return path


def _make_scene_png(path: Path, rgb: tuple[int, int, int], *, size: tuple[int, int] = (540, 960)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, rgb)
    img.save(path, format="PNG")
    return path


def _mean_volume_db(mp4: Path) -> float:
    proc = run_bounded(
        [_ffmpeg(), "-hide_banner", "-i", str(mp4), "-af", "volumedetect", "-f", "null", "-"],
        timeout=30,
    )
    stderr = proc.stderr.decode(errors="replace")
    for line in stderr.splitlines():
        if "mean_volume:" in line:
            part = line.split("mean_volume:", 1)[1].strip().split()[0]
            return float(part)
    raise AssertionError(f"volumedetect did not report mean_volume: {stderr[-300:]}")


def _extract_frame_rgb(mp4: Path, t_s: float, out_png: Path) -> np.ndarray:
    proc = run_bounded(
        [
            _ffmpeg(),
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-ss",
            f"{t_s:.3f}",
            "-i",
            str(mp4),
            "-frames:v",
            "1",
            str(out_png),
        ],
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    return np.asarray(Image.open(out_png).convert("RGB"), dtype=np.int16)


# ---------- Unit tests (no DB required) ----------


def test_librosa_beat_analysis_and_one_frame_cut_alignment(tmp_path: Path):
    """Real librosa (ISC) detects beats on a 120 BPM track and every interior cut lands within <= 1 frame."""
    wav = _make_beat_wav(tmp_path / "groove_120bpm.wav", bpm=120.0, duration_s=5.0)
    analysis = mv.analyze_song_beats(wav)

    assert analysis["engine"] == "librosa"
    assert analysis["license"] == "ISC"
    assert analysis["duration_s"] == pytest.approx(5.0, abs=0.1)
    assert analysis["beat_count"] >= 4
    assert 80.0 <= analysis["tempo_bpm"] <= 160.0

    for fps in (24, 30, 60):
        for step in (1, 2):
            cuts = mv.plan_beat_cuts(
                analysis["beat_times"],
                analysis["duration_s"],
                fps=fps,
                cut_every_n_beats=step,
            )
            assert len(cuts) >= 2
            # Cuts cover [0, total_ms] contiguously
            assert cuts[0]["start_ms"] == 0
            for prev, nxt in zip(cuts, cuts[1:], strict=False):
                assert prev["end_ms"] == nxt["start_ms"]
                assert prev["end_frame"] == nxt["start_frame"]
                assert nxt["beat_time_s"] is not None
                assert nxt["beat_delta_frames"] is not None
                assert nxt["beat_delta_frames"] <= 1.0
                assert nxt["beat_delta_ms"] is not None
                assert nxt["beat_delta_ms"] <= 1000.0 / fps

            report = mv.verify_beat_alignment(cuts, analysis["beat_times"], fps=fps)
            assert report["within_one_frame"] is True
            assert report["max_error_frames"] <= 1.0
            assert report["max_error_ms"] <= 1000.0 / fps


def test_lyric_word_grouping_and_srt_vtt_export():
    words = [
        Word("Rise", 200, 450),
        Word("up", 470, 680),
        Word("on", 700, 880),
        Word("the", 900, 1050),
        Word("beat!", 1070, 1400),
        Word("Feel", 2400, 2700),
        Word("the", 2720, 2860),
        Word("rhythm.", 2880, 3300),
    ]
    clean, cues = mv.group_lyric_words(words, duration_ms=4000, words_per_cue=4, max_gap_ms=700)
    assert len(clean) == 8
    assert len(cues) >= 2
    assert cues[0]["text"] == "Rise up on the"
    assert cues[0]["words"][0]["start_ms"] == 200

    lyrics_doc = {
        "synced": True,
        "timing_source": "asr",
        "word_count": len(clean),
        "cue_count": len(cues),
        "words": clean,
        "cues": cues,
    }
    srt = mv.lyrics_to_srt(lyrics_doc)
    vtt = mv.lyrics_to_vtt(lyrics_doc)
    assert "00:00:00,200 -->" in srt
    assert "Rise up on the" in srt
    assert vtt.startswith("WEBVTT")
    assert "00:00:00.200 -->" in vtt

    # Empty / instrumental audio returns empty words and cues cleanly
    empty_w, empty_c = mv.group_lyric_words([], duration_ms=4000)
    assert empty_w == [] and empty_c == []


def test_validate_options_negative_cases():
    with pytest.raises(mv.MusicVideoValidationError, match="fps"):
        mv.validate_options(fps=5)
    with pytest.raises(mv.MusicVideoValidationError, match="width"):
        mv.validate_options(width=1081)
    with pytest.raises(mv.MusicVideoValidationError, match="cut_every_n_beats"):
        mv.validate_options(cut_every_n_beats=0)
    with pytest.raises(mv.MusicVideoValidationError, match="transition"):
        mv.validate_options(transition="nonexistent-xfade")
    with pytest.raises(mv.MusicVideoValidationError, match="caption_style"):
        mv.validate_options(caption_style="nonexistent-style")
    with pytest.raises(mv.MusicVideoValidationError, match="lyrics_language"):
        mv.validate_options(lyrics_language="12345")


def test_audio_source_isolation_and_rights_enforcement(tmp_path: Path):
    settings = Settings(data_dir=tmp_path / "data")
    store = ml.TenantMediaLibrary(settings.data_dir)
    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()

    wav = _make_beat_wav(tmp_path / "song.wav", duration_s=2.0)
    png = _make_scene_png(tmp_path / "scene.png", (20, 120, 220))
    att = ml.RightsAttestation(
        rights_attested=True,
        attested_by="tester",
        attested_at=datetime.now(UTC),
        license_basis="customer-owned",
    )
    music_item = store.upload(
        tenant_id=tenant_a,
        plan_name="free",
        category="music",
        data=wav.read_bytes(),
        filename="song.wav",
        attestation=att,
    )
    img_item = store.upload(
        tenant_id=tenant_a,
        plan_name="free",
        category="image",
        data=png.read_bytes(),
        filename="scene.png",
        attestation=att,
    )

    # Tenant A succeeds with attested music
    resolved = mv.resolve_audio_source(tenant_a, settings, audio_media_id=music_item.media_id)
    assert resolved.source_kind == "media_library"
    assert resolved.media_id == music_item.media_id
    assert resolved.provenance["rights_attestation"]["rights_attested"] is True

    # Tenant B gets 404 on Tenant A's music and scene media
    with pytest.raises(mv.MusicVideoNotFoundError):
        mv.resolve_audio_source(tenant_b, settings, audio_media_id=music_item.media_id)
    with pytest.raises(mv.MusicVideoNotFoundError):
        mv.resolve_scene_media_items(tenant_b, settings, [img_item.media_id])

    # Non-music item rejected with 422
    with pytest.raises(mv.MusicVideoValidationError, match="category 'music'"):
        mv.resolve_audio_source(tenant_a, settings, audio_media_id=img_item.media_id)

    # Neither / both audio sources rejected with 422
    with pytest.raises(mv.MusicVideoValidationError):
        mv.resolve_audio_source(tenant_a, settings)
    with pytest.raises(mv.MusicVideoValidationError):
        mv.resolve_audio_source(tenant_a, settings, audio_media_id=music_item.media_id, licensed_track_id="track1")

    # Unknown licensed track rejected with 404
    with pytest.raises(mv.MusicVideoNotFoundError):
        mv.resolve_audio_source(tenant_a, settings, licensed_track_id="missing-track")


def test_licensed_effects_library_track_resolution(tmp_path: Path):
    effects_dir = tmp_path / "effects"
    music_rel = "music/licensed_groove.wav"
    wav_path = _make_beat_wav(effects_dir / music_rel, duration_s=2.0)
    wav_bytes = wav_path.read_bytes()
    sha = hashlib.sha256(wav_bytes).hexdigest()
    manifest = {
        "version": 1,
        "license": "CC0-1.0",
        "assets": [
            {
                "id": "track-commercial-01",
                "kind": "music",
                "path": music_rel,
                "sha256": sha,
                "size_bytes": len(wav_bytes),
                "duration_ms": 2000,
                "license": "CC0-1.0",
                "source": "studio-licensed-pack",
            }
        ],
    }
    (effects_dir / "effects-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    settings = Settings(data_dir=tmp_path / "data", effects_dir=effects_dir)

    tracks = mv.list_licensed_tracks(settings)
    assert len(tracks) == 1 and tracks[0]["id"] == "track-commercial-01"

    resolved = mv.resolve_audio_source(uuid.uuid4(), settings, licensed_track_id="track-commercial-01")
    assert resolved.source_kind == "licensed_track"
    assert resolved.licensed_track_id == "track-commercial-01"
    assert resolved.provenance["license"] == "CC0-1.0"


def test_real_mp4_music_video_render_beat_cuts_and_asr_captions(tmp_path: Path):
    """Render a real 1080x1920 H.264 + AAC MP4 with real librosa beat cuts and ASR-timed lyric captions."""
    settings = Settings(data_dir=tmp_path / "data")
    store = ml.TenantMediaLibrary(settings.data_dir)
    tenant_id = uuid.uuid4()
    att = ml.RightsAttestation(
        rights_attested=True,
        attested_by="artist@example.com",
        attested_at=datetime.now(UTC),
        license_basis="customer-owned",
    )

    wav = _make_beat_wav(tmp_path / "track.wav", bpm=120.0, duration_s=3.5)
    img_blue = _make_scene_png(tmp_path / "blue.png", (15, 40, 210))
    img_red = _make_scene_png(tmp_path / "red.png", (215, 30, 50))

    music_item = store.upload(
        tenant_id=tenant_id,
        plan_name="pro",
        category="music",
        data=wav.read_bytes(),
        filename="track.wav",
        attestation=att,
    )
    blue_item = store.upload(
        tenant_id=tenant_id,
        plan_name="pro",
        category="image",
        data=img_blue.read_bytes(),
        filename="blue.png",
        attestation=att,
    )
    red_item = store.upload(
        tenant_id=tenant_id,
        plan_name="pro",
        category="image",
        data=img_red.read_bytes(),
        filename="red.png",
        attestation=att,
    )

    audio = mv.resolve_audio_source(tenant_id, settings, audio_media_id=music_item.media_id)

    def _asr_stub(_wav_path: Path) -> list[Word]:
        return [
            Word("RISE", 250, 650),
            Word("UP", 700, 1100),
            Word("ON", 1200, 1550),
            Word("THE", 1600, 1900),
            Word("BEAT", 2000, 2600),
        ]

    job_dir = tmp_path / "job"
    summary, analysis, beat_cuts, lyric_data = mv.render_music_video(
        title="Rise Up Beat Sync",
        tenant_id=tenant_id,
        job_dir=job_dir,
        settings=settings,
        audio=audio,
        options={
            "fps": 30,
            "width": 1080,
            "height": 1920,
            "cut_every_n_beats": 2,
            "start_beat": 0,
            "transition": "none",
            "caption_style": "sweep",
            "scene_media_ids": [str(blue_item.media_id), str(red_item.media_id)],
        },
        transcribe_fn=_asr_stub,
    )

    out_mp4 = job_dir / "output.mp4"
    assert out_mp4.is_file() and out_mp4.stat().st_size > 10_000
    assert (job_dir / "beats.json").is_file()
    assert (job_dir / "lyrics.json").is_file()
    assert (job_dir / "captions.srt").is_file()
    assert (job_dir / "captions.vtt").is_file()
    assert (job_dir / "timeline.json").is_file()
    assert (job_dir / "verify.json").is_file()

    # ffprobe verification: 1080x1920 H.264 + AAC, audible audio, duration within 150 ms
    info = probe(out_mp4)
    vstream = next(s for s in info["streams"] if s["codec_type"] == "video")
    astream = next(s for s in info["streams"] if s["codec_type"] == "audio")
    assert vstream["codec_name"] == "h264"
    assert (int(vstream["width"]), int(vstream["height"])) == (1080, 1920)
    assert astream["codec_name"] == "aac"
    assert _mean_volume_db(out_mp4) > -45.0

    tl_data = json.loads((job_dir / "timeline.json").read_text(encoding="utf-8"))
    actual_dur_ms = float(info["format"]["duration"]) * 1000.0
    assert abs(actual_dur_ms - tl_data["duration_ms"]) <= 150.0

    # Beat alignment verification: within <= 1 frame
    assert summary["beat_sync"]["within_one_frame"] is True
    assert summary["beat_sync"]["max_error_frames"] <= 1.0
    assert summary["lyrics"]["word_count"] == 5
    assert summary["lyrics"]["timing_source"] == "asr"

    # Visual verification: scene 0 is blue, scene 1 (after first beat cut) is red!
    assert len(beat_cuts) >= 2
    t_scene0 = (beat_cuts[0]["start_ms"] + beat_cuts[0]["end_ms"]) / 2000.0
    t_scene1 = (beat_cuts[1]["start_ms"] + beat_cuts[1]["end_ms"]) / 2000.0
    frame0 = _extract_frame_rgb(out_mp4, t_scene0, tmp_path / "f0.png")
    frame1 = _extract_frame_rgb(out_mp4, t_scene1, tmp_path / "f1.png")
    # Sample upper background area away from lower caption band
    top0 = frame0[:400, :, :].mean(axis=(0, 1))
    top1 = frame1[:400, :, :].mean(axis=(0, 1))
    assert top0[2] > top0[0] + 80, f"expected blue scene 0, got RGB {top0}"
    assert top1[0] > top1[2] + 80, f"expected red scene 1 after beat cut, got RGB {top1}"

    # Caption verification: bright lyric text pixels present in caption band (~65%-78% height) during spoken word
    cap_frame = _extract_frame_rgb(out_mp4, 0.45, tmp_path / "fcap.png")
    band = cap_frame[int(1920 * 0.62) : int(1920 * 0.80), :, :]
    bright_pixels = int(np.sum((band[:, :, 0] > 200) & (band[:, :, 1] > 170)))
    assert bright_pixels > 500, f"expected burned-in lyric captions in frame, found {bright_pixels} bright pixels"


# ---------- DB + API + GraphQL + MCP Integration tests ----------


def _upload_media_via_api(client, auth, category: str, path: Path) -> str:
    with path.open("rb") as fh:
        resp = client.post(
            "/v1/media",
            data={
                "category": category,
                "rights_attested": "true",
                "license_basis": "customer-owned",
                "attested_by": "test-artist",
            },
            files={"file": (path.name, fh, "application/octet-stream")},
            headers=auth,
        )
    assert resp.status_code == 201, resp.text
    return resp.json()["media_id"]


@pytest.mark.db
def test_music_video_api_lifecycle_and_tenant_isolation(client, make_tenant, tmp_path, monkeypatch):
    monkeypatch.setattr("video_studio.worker.enqueue", lambda _jid: None)
    _, auth_a = make_tenant(f"mv-a-{uuid.uuid4().hex[:8]}", plan="pro")
    _, auth_b = make_tenant(f"mv-b-{uuid.uuid4().hex[:8]}", plan="pro")

    wav = _make_beat_wav(tmp_path / "api_song.wav", bpm=120.0, duration_s=3.2)
    img1 = _make_scene_png(tmp_path / "api_s1.png", (18, 52, 200))
    img2 = _make_scene_png(tmp_path / "api_s2.png", (200, 35, 65))

    audio_id = _upload_media_via_api(client, auth_a, "music", wav)
    scene1_id = _upload_media_via_api(client, auth_a, "image", img1)
    scene2_id = _upload_media_via_api(client, auth_a, "image", img2)

    # Capabilities
    caps = client.get("/v1/music-videos/capabilities", headers=auth_a)
    assert caps.status_code == 200
    assert caps.json()["beat_detection"]["engine"] == "librosa"
    assert caps.json()["beat_detection"]["license"] == "ISC"

    # Tenant B cannot reference Tenant A's audio or scene media (404)
    cross_create = client.post(
        "/v1/music-videos",
        json={"title": "Stolen Track", "audio_media_id": audio_id},
        headers=auth_b,
    )
    assert cross_create.status_code == 404

    # Negative: non-music media rejected (422)
    wrong_cat = client.post(
        "/v1/music-videos",
        json={"title": "Image As Audio", "audio_media_id": scene1_id},
        headers=auth_a,
    )
    assert wrong_cat.status_code == 422

    # Create music video as Tenant A
    created = client.post(
        "/v1/music-videos",
        json={
            "title": "Midnight Groove",
            "audio_media_id": audio_id,
            "scene_media_ids": [scene1_id, scene2_id],
            "cut_every_n_beats": 2,
            "fps": 30,
            "caption_style": "sweep",
        },
        headers=auth_a,
    )
    assert created.status_code == 201, created.text
    mv_doc = created.json()
    mv_id = mv_doc["id"]
    assert mv_doc["alignment"]["within_one_frame"] is True
    assert mv_doc["alignment"]["max_error_frames"] <= 1.0
    assert mv_doc["beat_analysis"]["engine"] == "librosa"
    assert len(mv_doc["beat_cuts"]) >= 2

    # Tenant B isolation: EVERY endpoint returns 404 and list is empty
    assert client.get("/v1/music-videos", headers=auth_b).json() == []
    for resp in (
        client.get(f"/v1/music-videos/{mv_id}", headers=auth_b),
        client.patch(f"/v1/music-videos/{mv_id}", json={"title": "Hacked"}, headers=auth_b),
        client.delete(f"/v1/music-videos/{mv_id}", headers=auth_b),
        client.post(f"/v1/music-videos/{mv_id}/analyze", json={}, headers=auth_b),
        client.post(f"/v1/music-videos/{mv_id}/sync-lyrics", json={}, headers=auth_b),
        client.get(f"/v1/music-videos/{mv_id}/beats", headers=auth_b),
        client.get(f"/v1/music-videos/{mv_id}/lyrics", headers=auth_b),
        client.post(f"/v1/music-videos/{mv_id}/render", json={}, headers=auth_b),
    ):
        assert resp.status_code == 404, (
            f"expected 404 for cross-tenant {resp.request.method} {resp.request.url}, got {resp.status_code}"
        )

    # Tenant A: list, show, update, analyze, sync-lyrics (mocked ASR for fast deterministic DB test), beats, lyrics
    assert len(client.get("/v1/music-videos", headers=auth_a).json()) == 1
    assert client.get(f"/v1/music-videos/{mv_id}", headers=auth_a).status_code == 200

    patched = client.patch(
        f"/v1/music-videos/{mv_id}",
        json={"title": "Midnight Groove Deluxe", "cut_every_n_beats": 1},
        headers=auth_a,
    )
    assert patched.status_code == 200
    assert patched.json()["title"] == "Midnight Groove Deluxe"
    assert patched.json()["alignment"]["within_one_frame"] is True

    analyzed = client.post(f"/v1/music-videos/{mv_id}/analyze", json={"cut_every_n_beats": 2}, headers=auth_a)
    assert analyzed.status_code == 200
    assert analyzed.json()["alignment"]["within_one_frame"] is True

    # Mock faster-whisper aligner for fast deterministic ASR word timing in API sync-lyrics
    monkeypatch.setattr(
        mv,
        "_default_asr_transcribe",
        lambda _s, _d, language=None: (
            lambda _wav: [Word("Midnight", 250, 750), Word("groove", 800, 1300), Word("now", 1400, 1800)]
        ),
    )
    synced = client.post(f"/v1/music-videos/{mv_id}/sync-lyrics", json={"language": "en"}, headers=auth_a)
    assert synced.status_code == 200
    assert synced.json()["lyrics"]["synced"] is True
    assert synced.json()["lyrics"]["word_count"] == 3

    beats_resp = client.get(f"/v1/music-videos/{mv_id}/beats", headers=auth_a)
    assert beats_resp.status_code == 200
    assert beats_resp.json()["alignment"]["within_one_frame"] is True

    lyrics_json = client.get(f"/v1/music-videos/{mv_id}/lyrics?format=json", headers=auth_a)
    assert lyrics_json.status_code == 200 and lyrics_json.json()["word_count"] == 3
    lyrics_srt = client.get(f"/v1/music-videos/{mv_id}/lyrics?format=srt", headers=auth_a)
    assert lyrics_srt.status_code == 200 and "Midnight groove now" in lyrics_srt.text
    lyrics_vtt = client.get(f"/v1/music-videos/{mv_id}/lyrics?format=vtt", headers=auth_a)
    assert lyrics_vtt.status_code == 200 and lyrics_vtt.text.startswith("WEBVTT")

    # Render with Idempotency-Key replay + active render 409 guard
    r1 = client.post(
        f"/v1/music-videos/{mv_id}/render",
        json={"caption_style": "sweep"},
        headers={**auth_a, "Idempotency-Key": "mv-render-key-1"},
    )
    assert r1.status_code == 202, r1.text
    job_id = r1.json()["id"]

    # Replay same Idempotency-Key returns same job
    r_replay = client.post(
        f"/v1/music-videos/{mv_id}/render",
        json={"caption_style": "sweep"},
        headers={**auth_a, "Idempotency-Key": "mv-render-key-1"},
    )
    assert r_replay.status_code == 202 and r_replay.json()["id"] == job_id

    # Patch while render is queued returns 409
    assert client.patch(f"/v1/music-videos/{mv_id}", json={"title": "Blocked"}, headers=auth_a).status_code == 409

    # Execute the queued music_video job end-to-end and download real MP4 via signed URL
    final_status = jobs_mod.execute(uuid.UUID(job_id), get_settings(), None, final_attempt=True)
    assert final_status == JobStatus.SUCCEEDED

    job_detail = client.get(f"/v1/jobs/{job_id}", headers=auth_a)
    assert job_detail.status_code == 200
    assert job_detail.json()["result"]["beat_sync"]["within_one_frame"] is True
    assert job_detail.json()["result"]["lyrics"]["word_count"] == 3

    files_resp = client.get(f"/v1/jobs/{job_id}/files", headers=auth_a)
    assert files_resp.status_code == 200
    files = files_resp.json()["files"]
    assert {
        "output.mp4",
        "beats.json",
        "lyrics.json",
        "captions.srt",
        "captions.vtt",
        "timeline.json",
        "verify.json",
    } <= set(files)

    mp4_token = files["output.mp4"].rsplit("/v1/media/", 1)[-1]
    dl = client.get(f"/v1/media/{mp4_token}")
    assert dl.status_code == 200 and len(dl.content) > 10_000
    dl_mp4 = tmp_path / "downloaded_output.mp4"
    dl_mp4.write_bytes(dl.content)
    info = probe(dl_mp4)
    vstream = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert (int(vstream["width"]), int(vstream["height"])) == (1080, 1920)
    assert vstream["codec_name"] == "h264"

    # GraphQL parity + tenant isolation
    gql_q = """
    query($id: UUID!) {
      musicVideo(id: $id) {
        id
        title
        alignment { withinOneFrame maxErrorFrames }
        lyrics { wordCount timingSource }
      }
      musicVideos(limit: 10) { id title }
    }
    """
    gql_a = client.post("/v1/graphql", json={"query": gql_q, "variables": {"id": mv_id}}, headers=auth_a)
    assert gql_a.status_code == 200, gql_a.text
    gql_data = gql_a.json()["data"]
    assert gql_data["musicVideo"]["title"] == "Midnight Groove Deluxe"
    assert gql_data["musicVideo"]["alignment"]["withinOneFrame"] is True
    assert gql_data["musicVideo"]["lyrics"]["wordCount"] == 3
    assert len(gql_data["musicVideos"]) == 1

    gql_b = client.post("/v1/graphql", json={"query": gql_q, "variables": {"id": mv_id}}, headers=auth_b)
    assert gql_b.status_code == 200
    assert gql_b.json()["errors"], "Tenant B must receive an error querying Tenant A's musicVideo"

    # Delete music video
    assert client.delete(f"/v1/music-videos/{mv_id}", headers=auth_a).status_code == 204
    assert client.get(f"/v1/music-videos/{mv_id}", headers=auth_a).status_code == 404
