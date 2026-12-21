"""End-to-end API, worker, real-media, tenant-isolation, and MCP tests for VS-08-001 and VS-08-002."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from unittest import mock

import pytest

from tests.test_transcript_cuts import (
    _decode_pcm_mono_48k,
    _ffprobe_json,
    _goertzel_power,
    _grab_frame_rgb,
    _synthesize_three_part_source_mp4,
)
from tests.upload_fixtures import needs_ffmpeg
from video_studio import caption_pipeline as cp
from video_studio.config import get_settings
from video_studio.db import JobStatus
from video_studio.edit_ops import Word
from video_studio.jobs import execute
from video_studio.storage import job_dir
from video_studio.timeline import Timeline

THREE_PART_WORDS = [
    Word("welcome", 150, 650),  # 0
    Word("back", 700, 1200),  # 1
    Word("everyone", 1250, 1850),  # 2
    Word("um", 2000, 2450),  # 3 (filler)
    Word("wrong", 2450, 2950),  # 4 (to delete)
    Word("take", 2950, 3450),  # 5 (to delete)
    Word("delete", 3450, 4000),  # 6 (to delete)
    Word("here", 4120, 4520),  # 7
    Word("is", 4560, 4850),  # 8
    Word("the", 4890, 5180),  # 9
    Word("result.", 5220, 5850),  # 10
]

SPANISH_FILLER_WORDS = [
    Word("Hoy", 100, 400),  # 0 (retake)
    Word("vamos", 420, 720),  # 1 (retake)
    Word("a", 740, 880),  # 2 (retake)
    Word("este", 920, 1250),  # 3 (Spanish default filler)
    Word("hoy", 1300, 1600),  # 4 (kept final take)
    Word("vamos", 1620, 1920),  # 5 (kept)
    Word("a", 1940, 2080),  # 6 (kept)
    Word("o", 2150, 2320),  # 7 (Spanish phrase filler "o sea")
    Word("sea", 2360, 2600),  # 8 (Spanish phrase filler "o sea")
    Word("básicamente", 2700, 3200),  # 9 (custom extra filler)
    Word("construir", 3350, 4100),  # 10 (kept)
    Word("rápido.", 4200, 5200),  # 11 (kept)
]


def _upload_video(client, headers: dict[str, str], path: Path) -> str:
    data = path.read_bytes()
    created = client.post(
        "/v1/uploads",
        json={"filename": path.name, "size_bytes": len(data)},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    upload_id = created.json()["id"]
    patched = client.patch(
        f"/v1/uploads/{upload_id}",
        content=data,
        headers={**headers, "Upload-Offset": "0", "Content-Type": "application/octet-stream"},
    )
    assert patched.status_code == 200, patched.text
    completed = client.post(f"/v1/uploads/{upload_id}/complete", headers=headers)
    assert completed.status_code == 200, completed.text
    assert completed.json()["status"] == "ready"
    return upload_id


def test_filler_catalog_endpoint_positive_and_negative(client, make_tenant) -> None:
    # Unauthenticated -> 401
    assert client.get("/v1/transcript-cuts/fillers").status_code == 401

    _, headers = make_tenant("fillers-cat")
    res = client.get("/v1/transcript-cuts/fillers", headers=headers)
    assert res.status_code == 200
    body = res.json()
    assert {"en", "es", "fr", "de", "pt", "it", "ja"}.issubset(set(body["languages"]))
    assert "um" in body["fillers"]["en"]["words"]
    assert "o sea" in body["fillers"]["es"]["phrases"]

    # BCP-47 region tag normalized cleanly
    es = client.get("/v1/transcript-cuts/fillers", params={"language": "es-MX"}, headers=headers)
    assert es.status_code == 200
    assert es.json()["language"] == "es"
    assert "este" in es.json()["words"]

    # Unsupported language -> 404
    missing = client.get("/v1/transcript-cuts/fillers", params={"language": "zz"}, headers=headers)
    assert missing.status_code == 404


@needs_ffmpeg
def test_vs_08_001_configurable_per_language_fillers_and_timeline_cut_list(
    client, make_tenant, monkeypatch, tmp_path: Path
) -> None:
    """VS-08-001: upload a real 1080x1920 MP4, remove Spanish fillers + custom extra fillers + bad takes,
    verify timeline.json before/after durations + cut_list, synced captions, and ffprobe output."""
    monkeypatch.setattr("video_studio.worker.enqueue", mock.Mock())
    monkeypatch.setattr(cp, "load_speech_model", lambda _settings: None)
    monkeypatch.setattr(
        cp,
        "whisper_transcriber",
        lambda _settings, deadline=None: lambda wav, language, keep: (SPANISH_FILLER_WORDS, "es"),
    )

    tenant_a, headers_a = make_tenant("vs08-001-owner", plan="pro")
    _, headers_b = make_tenant("vs08-001-other", plan="pro")

    src_mp4 = _synthesize_three_part_source_mp4(tmp_path / "spanish_6s.mp4", fps=30)
    upload_id = _upload_video(client, headers_a, src_mp4)

    created = client.post(
        "/v1/jobs",
        json={
            "source_upload_id": upload_id,
            "captions": {
                "style": "pop",
                "remove_silences": False,
                "remove_fillers": True,
                "remove_bad_takes": True,
                "filler_language": "es-MX",
                "filler_words": ["básicamente"],
                "replace_default_fillers": False,
                "zoom": False,
                "hook_title": False,
            },
        },
        headers=headers_a,
    )
    assert created.status_code == 202, created.text
    job_id = uuid.UUID(created.json()["id"])

    # Before job succeeds, transcript view returns 409
    assert client.get(f"/v1/jobs/{job_id}/transcript", headers=headers_a).status_code == 409

    status = execute(job_id, get_settings(), None, final_attempt=True)
    assert status == JobStatus.SUCCEEDED

    # Inspect rendered artifacts & timeline.json
    jdir = job_dir(get_settings().data_dir, uuid.UUID(tenant_a), job_id)
    out_mp4 = jdir / "output.mp4"
    tl_raw = json.loads((jdir / "timeline.json").read_text(encoding="utf-8"))
    tl = Timeline.model_validate(tl_raw)
    assert tl.before_duration_ms == 6000
    assert tl.after_duration_ms == tl.duration_ms
    assert tl.after_duration_ms < 5000
    assert tl.removed_duration_ms == tl.before_duration_ms - tl.after_duration_ms
    assert tl.cut_list is not None
    assert len(tl.cut_list["segments"]) >= 1
    reasons = {r["reason"] for r in tl.cut_list["removals"]}
    assert "filler" in reasons or "retake" in reasons

    # Captions stay in sync and contain NO removed fillers ("este", "o sea", "básicamente")
    transcript = json.loads((jdir / "transcript.json").read_text(encoding="utf-8"))
    word_texts = [w["text"].lower() for w in transcript["words"]]
    assert "este" not in word_texts
    assert "básicamente" not in word_texts
    assert "construir" in word_texts and "rápido." in word_texts
    srt = (jdir / "captions.srt").read_text(encoding="utf-8").lower()
    assert "básicamente" not in srt and "este" not in srt and "construir" in srt

    # ffprobe verification on real playable MP4
    probe = _ffprobe_json(out_mp4)
    streams = {s["codec_type"]: s for s in probe["streams"]}
    assert streams["video"]["codec_name"] == "h264"
    assert (streams["video"]["width"], streams["video"]["height"]) == (1080, 1920)
    assert streams["audio"]["codec_name"] == "aac"
    probed_ms = round(float(probe["format"]["duration"]) * 1000)
    assert abs(probed_ms - tl.after_duration_ms) <= 150

    # Tenant isolation: another tenant gets 404 on transcript view & cut endpoints
    assert client.get(f"/v1/jobs/{job_id}/transcript", headers=headers_b).status_code == 404
    assert (
        client.post(
            f"/v1/jobs/{job_id}/transcript/cuts/preview",
            json={"deleted_word_indices": [4]},
            headers=headers_b,
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"/v1/jobs/{job_id}/transcript/cuts",
            json={"deleted_word_indices": [4]},
            headers=headers_b,
        ).status_code
        == 404
    )


@needs_ffmpeg
def test_vs_08_002_text_based_word_deletion_child_job_and_single_frame_sync(
    client, make_tenant, monkeypatch, tmp_path: Path
) -> None:
    """VS-08-002: dashboard transcript view -> preview -> delete words producing a child job ->
    real 1080x1920 MP4 verified with ffprobe, frame color, caption burn-in, and Goertzel onset <= 1 frame."""
    monkeypatch.setattr("video_studio.worker.enqueue", mock.Mock())
    monkeypatch.setattr(cp, "load_speech_model", lambda _settings: None)
    monkeypatch.setattr(
        cp,
        "whisper_transcriber",
        lambda _settings, deadline=None: lambda wav, language, keep: (THREE_PART_WORDS, "en"),
    )

    tenant_a, headers_a = make_tenant("vs08-002-owner", plan="pro")
    _, headers_b = make_tenant("vs08-002-other", plan="pro")

    src_mp4 = _synthesize_three_part_source_mp4(tmp_path / "three_part_6s.mp4", fps=30)
    upload_id = _upload_video(client, headers_a, src_mp4)

    # 1. Initial upload job with no cuts so all 11 source words are transcribed & preserved
    parent_res = client.post(
        "/v1/jobs",
        json={
            "source_upload_id": upload_id,
            "captions": {
                "style": "pop",
                "remove_silences": False,
                "remove_fillers": False,
                "remove_bad_takes": False,
                "zoom": False,
                "hook_title": False,
            },
        },
        headers=headers_a,
    )
    assert parent_res.status_code == 202, parent_res.text
    parent_id = uuid.UUID(parent_res.json()["id"])
    assert execute(parent_id, get_settings(), None, final_attempt=True) == JobStatus.SUCCEEDED

    # 2. Dashboard transcript view returns all 11 indexed words
    tv_res = client.get(f"/v1/jobs/{parent_id}/transcript", headers=headers_a)
    assert tv_res.status_code == 200, tv_res.text
    tv = tv_res.json()
    assert tv["job_id"] == str(parent_id)
    assert tv["before_duration_ms"] == 6000
    assert tv["after_duration_ms"] == 6000
    assert len(tv["words"]) == 11
    assert [w["index"] for w in tv["words"]] == list(range(11))
    assert all(w["kept"] is True for w in tv["words"])

    # 3. Negative validation checks
    # Empty action -> 422
    assert client.post(f"/v1/jobs/{parent_id}/transcript/cuts", json={}, headers=headers_a).status_code == 422
    # Out-of-bounds word index -> 422
    assert (
        client.post(
            f"/v1/jobs/{parent_id}/transcript/cuts",
            json={"deleted_word_indices": [99]},
            headers=headers_a,
        ).status_code
        == 422
    )
    # Negative word index -> 422
    assert (
        client.post(
            f"/v1/jobs/{parent_id}/transcript/cuts",
            json={"deleted_word_indices": [-1]},
            headers=headers_a,
        ).status_code
        == 422
    )
    # Deleting every word -> 422
    assert (
        client.post(
            f"/v1/jobs/{parent_id}/transcript/cuts",
            json={"deleted_word_indices": list(range(11))},
            headers=headers_a,
        ).status_code
        == 422
    )

    # 4. Preview cut: delete filler "um" + words 4,5,6 ("wrong take delete") -> 6000ms -> 4000ms
    cut_body = {
        "deleted_word_indices": [4, 5, 6],
        "remove_fillers": True,
        "remove_retakes": False,
        "remove_silences": False,
        "fps": 30,
        "max_caption_words": 4,
    }
    prev_res = client.post(f"/v1/jobs/{parent_id}/transcript/cuts/preview", json=cut_body, headers=headers_a)
    assert prev_res.status_code == 200, prev_res.text
    prev = prev_res.json()
    assert prev["before_duration_ms"] == 6000
    assert prev["after_duration_ms"] == 4000
    assert prev["removed_duration_ms"] == 2000
    assert prev["max_boundary_drift_ms"] <= 34.0
    assert [w["text"] for w in prev["kept_words"]] == [
        "welcome",
        "back",
        "everyone",
        "here",
        "is",
        "the",
        "result.",
    ]

    # 5. Apply cut via API -> produces child job (`source_job_id == parent_id`, `kind == "transcript_cut"`)
    child_res = client.post(f"/v1/jobs/{parent_id}/transcript/cuts", json=cut_body, headers=headers_a)
    assert child_res.status_code == 202, child_res.text
    child_json = child_res.json()
    assert child_json["source_job_id"] == str(parent_id)
    assert child_json["source_upload_id"] == upload_id
    assert child_json["kind"] == "transcript_cut"
    child_id = uuid.UUID(child_json["id"])

    # Run child job worker
    assert execute(child_id, get_settings(), None, final_attempt=True) == JobStatus.SUCCEEDED

    # 6. Verify child job files, timeline.json, and real playable MP4 A/V + caption sync <= 1 frame
    files_res = client.get(f"/v1/jobs/{child_id}/files", headers=headers_a)
    assert files_res.status_code == 200
    assert {"output.mp4", "timeline.json", "captions.srt", "captions.vtt", "transcript.json"}.issubset(
        set(files_res.json()["files"])
    )

    child_dir = job_dir(get_settings().data_dir, uuid.UUID(tenant_a), child_id)
    out_mp4 = child_dir / "output.mp4"
    tl = Timeline.model_validate_json((child_dir / "timeline.json").read_text(encoding="utf-8"))
    assert tl.before_duration_ms == 6000
    assert tl.after_duration_ms == 4000
    assert tl.removed_duration_ms == 2000
    assert tl.cut_list is not None and len(tl.cut_list["segments"]) == 2

    probe = _ffprobe_json(out_mp4)
    streams = {s["codec_type"]: s for s in probe["streams"]}
    assert streams["video"]["codec_name"] == "h264"
    assert (streams["video"]["width"], streams["video"]["height"]) == (1080, 1920)
    assert streams["audio"]["codec_name"] == "aac"
    assert int(streams["audio"]["sample_rate"]) == 48000
    v_ms = round(float(streams["video"]["duration"]) * 1000)
    a_ms = round(float(streams["audio"]["duration"]) * 1000)
    assert abs(v_ms - 4000) <= 150
    assert abs(v_ms - a_ms) <= 34

    # Visual frame check: Navy at t=1.90s -> Emerald at t=2.05s, zero Bright Red leaked, burned white captions!
    img_190 = _grab_frame_rgb(out_mp4, 1.90, tmp_path / "api_190.png")
    img_205 = _grab_frame_rgb(out_mp4, 2.05, tmp_path / "api_205.png")
    px_190 = img_190.getpixel((540, 280))
    px_205 = img_205.getpixel((540, 280))
    assert px_190[0] < 90 and px_190[2] > px_190[0]
    assert px_205[0] < 90 and px_205[1] > 110 and (px_205[1] - px_205[0]) > 75

    img_cap_b = _grab_frame_rgb(out_mp4, 2.50, tmp_path / "api_cap_b.png")
    band_raw = img_cap_b.crop((100, 1260, 980, 1500)).tobytes()
    white_px = sum(
        1 for i in range(0, len(band_raw), 3) if band_raw[i] > 215 and band_raw[i + 1] > 215 and band_raw[i + 2] > 215
    )
    assert white_px >= 150

    # Audio Goertzel check: 1200 Hz deleted beep gone, 660 Hz Seg B onset within <= 1 frame (34ms) of 2000ms!
    src_pcm = _decode_pcm_mono_48k(src_mp4)
    out_pcm = _decode_pcm_mono_48k(out_mp4)
    sr = 48000
    src_1200 = _goertzel_power(src_pcm[int(2.1 * sr) : int(3.9 * sr)], 1200.0, sr)
    assert _goertzel_power(out_pcm, 1200.0, sr) < src_1200 * 0.02

    win = int(0.020 * sr)
    ref_660 = _goertzel_power(out_pcm[int(2.4 * sr) : int(3.6 * sr)], 660.0, sr)
    onset_ms: float | None = None
    for center_ms_x10 in range(18500, 22000, 20):
        c_s = center_ms_x10 / 10000.0
        idx0 = int(c_s * sr) - win // 2
        if _goertzel_power(out_pcm[idx0 : idx0 + win], 660.0, sr) >= 0.25 * ref_660:
            onset_ms = c_s * 1000.0
            break
    assert onset_ms is not None and abs(onset_ms - 2000.0) <= 34.0

    # 7. Child job's own transcript view shows words 3..6 cut and words 0..2, 7..10 kept!
    child_tv = client.get(f"/v1/jobs/{child_id}/transcript", headers=headers_a)
    assert child_tv.status_code == 200
    ctv = child_tv.json()
    assert ctv["source_job_id"] == str(parent_id)
    assert ctv["before_duration_ms"] == 6000 and ctv["after_duration_ms"] == 4000
    kept_indices = [w["index"] for w in ctv["words"] if w["kept"]]
    assert kept_indices == [0, 1, 2, 7, 8, 9, 10]

    # 8. Cross-tenant isolation on child job -> 404 everywhere
    assert client.get(f"/v1/jobs/{child_id}/transcript", headers=headers_b).status_code == 404
    assert client.get(f"/v1/jobs/{child_id}/files", headers=headers_b).status_code == 404
    assert (
        client.post(
            f"/v1/jobs/{child_id}/transcript/cuts",
            json={"deleted_word_indices": [0]},
            headers=headers_b,
        ).status_code
        == 404
    )

    # 9. MCP tools work end-to-end against the real API and enforce cross-tenant 404
    pytest.importorskip("mcp")
    from tests.test_mcp_server import _call, _json, _server

    server_a = _server(client, headers_a)
    fillers_mcp = _json(_call(server_a, "list_filler_words", language="es"))
    assert fillers_mcp["language"] == "es" and "este" in fillers_mcp["words"]

    tv_mcp = _json(_call(server_a, "get_job_transcript", job_id=str(parent_id)))
    assert len(tv_mcp["words"]) == 11

    prev_mcp = _json(
        _call(
            server_a,
            "preview_transcript_cuts",
            job_id=str(parent_id),
            deleted_word_indices=[4, 5, 6],
            remove_fillers=True,
        )
    )
    assert prev_mcp["after_duration_ms"] == 4000

    cut_mcp = _json(
        _call(
            server_a,
            "create_transcript_cut_job",
            job_id=str(parent_id),
            deleted_word_indices=[4, 5, 6],
            remove_fillers=True,
        )
    )
    assert cut_mcp["source_job_id"] == str(parent_id)

    server_b = _server(client, headers_b)
    denied = _call(server_b, "get_job_transcript", job_id=str(parent_id))
    assert denied.isError and "404" in denied.content[0].text


def test_topic_job_without_word_transcript_returns_409(client, make_tenant, monkeypatch) -> None:
    """Negative: a topic job without words.json gets 409 on transcript view and cuts."""
    monkeypatch.setattr("video_studio.worker.enqueue", mock.Mock())
    _, headers = make_tenant("topic-409")
    res = client.post("/v1/jobs", json={"topic": "How tides work"}, headers=headers)
    assert res.status_code == 202
    jid = res.json()["id"]
    # Queued job -> 409
    assert client.get(f"/v1/jobs/{jid}/transcript", headers=headers).status_code == 409
    assert (
        client.post(f"/v1/jobs/{jid}/transcript/cuts", json={"remove_fillers": True}, headers=headers).status_code
        == 409
    )


def test_transcript_cuts_apply_legacy_caption_styles_to_timeline_and_frames(
    client, make_tenant, monkeypatch, tmp_path: Path
) -> None:
    """Round-3 Finding 2: transcript cuts resolve legacy caption styles through cs.get_style."""
    import subprocess

    from video_studio import caption_styles as cs

    monkeypatch.setattr("video_studio.worker.enqueue", mock.Mock())
    monkeypatch.setattr(cp, "load_speech_model", lambda _settings: None)
    monkeypatch.setattr(
        cp,
        "whisper_transcriber",
        lambda _settings, deadline=None: lambda wav, language, keep: (THREE_PART_WORDS, "en"),
    )

    _, headers = make_tenant("r3-legacy-cut-styles", plan="pro")
    src = _synthesize_three_part_source_mp4(tmp_path / "three_legacy.mp4", fps=30)
    uid = _upload_video(client, headers, src)
    parent = client.post(
        "/v1/jobs",
        headers=headers,
        json={
            "source_upload_id": uid,
            "captions": {
                "style": "pop",
                "remove_silences": False,
                "remove_fillers": False,
                "remove_bad_takes": False,
                "zoom": False,
                "hook_title": False,
            },
        },
    )
    assert parent.status_code == 202, parent.text
    parent_id = uuid.UUID(parent.json()["id"])
    assert execute(parent_id, get_settings(), None, final_attempt=True) == JobStatus.SUCCEEDED

    frame_hashes: dict[str, str] = {}
    for style_id in ("finance-serious", "wave-text"):
        res = client.post(
            f"/v1/jobs/{parent_id}/transcript/cuts",
            headers=headers,
            json={
                "style": style_id,
                "deleted_word_indices": [4, 5, 6],
                "remove_fillers": True,
                "fps": 30,
                "max_caption_words": 4,
                "burn_captions": True,
            },
        )
        assert res.status_code == 202, res.text
        jid = uuid.UUID(res.json()["id"])
        assert execute(jid, get_settings(), None, final_attempt=True) == JobStatus.SUCCEEDED
        files = client.get(f"/v1/jobs/{jid}/files", headers=headers).json()["files"]
        timeline = client.get(files["timeline.json"].removeprefix("http://testserver")).json()
        expected_style = cs.get_style(style_id).caption_style.model_dump()
        assert timeline.get("caption_style") == expected_style, (
            f"style {style_id}: expected {expected_style}, got {timeline.get('caption_style')}"
        )
        out_mp4 = tmp_path / f"cut_{style_id}.mp4"
        out_mp4.write_bytes(client.get(files["output.mp4"].removeprefix("http://testserver")).content)
        frame_hash = (
            subprocess.check_output(
                ["ffmpeg", "-v", "error", "-i", str(out_mp4), "-map", "0:v:0", "-f", "hash", "-hash", "sha256", "-"]
            )
            .decode()
            .strip()
        )
        frame_hashes[style_id] = frame_hash

    assert frame_hashes["finance-serious"] != frame_hashes["wave-text"], (
        "distinct legacy caption styles rendered identical video frames"
    )
