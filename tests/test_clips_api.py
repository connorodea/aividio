"""Integration and unit tests for Magic Clips API (VS-07-003): POST /v1/clips, GET /v1/clips, GET /v1/clips/{id}."""

from __future__ import annotations

import json
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest
from PIL import Image

from video_studio import ingest
from video_studio.db import Job, JobStatus, Upload, UploadStatus, session_scope, utcnow
from video_studio.edit_ops import Word

pytestmark = pytest.mark.db

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe required",
)

THREE_CHAPTER_SRT = """1
00:00:00,000 --> 00:00:06,000
Why do 90% of creators fail in their first year?

2
00:00:06,000 --> 00:00:21,000
Never skip this secret hook rule: you can double your retention when you cut dead air immediately!

3
00:00:28,000 --> 00:00:48,000
We reviewed the routine spreadsheet numbers and updated the weekly checklist on Tuesday afternoon.

4
00:00:52,000 --> 00:00:58,000
How can you fix boring thumbnails in 3 minutes?

5
00:00:58,000 --> 00:01:13,000
Stop cluttering the frame and focus on one bold emotional contrast that sparks curiosity!
"""


def _synth_landscape_mp4(out_path: Path, duration_s: float = 75.0) -> Path:
    """Synthesize a landscape 1920x1080@30fps H.264+AAC MP4 with audible 440 Hz tone."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c=0x162447:s=1920x1080:r=30:d={duration_s:.3f}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:sample_rate=44100:duration={duration_s:.3f}",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "22",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
        str(out_path),
    ]
    subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL)
    return out_path


def _upload_video(client, headers: dict, mp4_path: Path, filename: str = "longform.mp4") -> dict:
    raw = mp4_path.read_bytes()
    created = client.post(
        "/v1/uploads",
        json={"filename": filename, "size_bytes": len(raw), "content_type": "video/mp4"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    uid = created.json()["id"]
    chunk = client.patch(
        f"/v1/uploads/{uid}",
        content=raw,
        headers={**headers, "Upload-Offset": "0", "Content-Type": "application/octet-stream"},
    )
    assert chunk.status_code == 200, chunk.text
    completed = client.post(f"/v1/uploads/{uid}/complete", headers=headers)
    assert completed.status_code == 200, completed.text
    return completed.json()


def _ffprobe(path: Path) -> dict:
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(proc.stdout)


def _extract_frame(mp4_path: Path, t_s: float, out_png: Path) -> Path:
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-ss",
            f"{t_s:.2f}",
            "-i",
            str(mp4_path),
            "-frames:v",
            "1",
            str(out_png),
        ],
        check=True,
        stdin=subprocess.DEVNULL,
    )
    return out_png


def _audio_mean_volume_db(mp4_path: Path) -> float:
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-i", str(mp4_path), "-af", "volumedetect", "-f", "null", "-"],
        check=True,
        capture_output=True,
        text=True,
    )
    for line in proc.stderr.splitlines():
        if "mean_volume:" in line:
            return float(line.split("mean_volume:")[1].strip().split()[0])
    raise AssertionError(f"volumedetect missing mean_volume: {proc.stderr}")


@needs_ffmpeg
def test_post_clips_renders_scored_vertical_captioned_shorts_and_bills_clip_seconds(client, make_tenant, tmp_path):
    """Full real-media E2E: upload 75s landscape MP4 -> POST /v1/clips -> N vertical 1080x1920 captioned MP4s,
    score-sorted GET /v1/clips, ffprobe + caption pixel + audible audio verification, and clip-only quota billing."""
    _, headers = make_tenant("magic-clips-e2e", plan="pro")
    src_mp4 = _synth_landscape_mp4(tmp_path / "source_75s.mp4", duration_s=75.0)
    up = _upload_video(client, headers, src_mp4, filename="keynote_75s.mp4")

    resp = client.post(
        "/v1/clips",
        json={
            "upload_id": up["id"],
            "count": 2,
            "min_seconds": 15,
            "max_seconds": 25,
            "srt": THREE_CHAPTER_SRT,
            "name": "Keynote Shorts",
        },
        headers=headers,
    )
    assert resp.status_code == 202, resp.text
    batch = resp.json()
    assert batch["upload_id"] == up["id"]
    assert batch["name"] == "Keynote Shorts"
    assert batch["clip_count"] == 2
    assert len(batch["clips"]) == 2
    assert batch["source_duration_ms"] >= 74_000
    # Quota bills produced clips (~21s + ~21s = 42s), strictly less than 75s source length.
    assert 30 <= batch["planned_render_seconds"] <= 50
    assert batch["planned_render_seconds"] < 75

    # Every clip carries score, reasons, virality, and is sorted strictly descending by score.
    scores = [c["score"] for c in batch["clips"]]
    assert scores == sorted(scores, reverse=True)
    for clip in batch["clips"]:
        assert clip["status"] == "succeeded"
        assert clip["score"] > 0
        assert isinstance(clip["reasons"], list) and len(clip["reasons"]) >= 1
        assert clip["virality"]["total"] > 0
        assert clip["title"]

        # Download the rendered vertical captioned MP4 through the signed files API and verify with ffprobe.
        files_r = client.get(f"/v1/jobs/{clip['job_id']}/files", headers=headers)
        assert files_r.status_code == 200, files_r.text
        links = files_r.json()["files"]
        assert "output.mp4" in links and "captions.srt" in links and "timeline.json" in links

        mp4_resp = client.get(links["output.mp4"])
        assert mp4_resp.status_code == 200
        dl_mp4 = tmp_path / f"short_{clip['clip_index']}.mp4"
        dl_mp4.write_bytes(mp4_resp.content)

        probe = _ffprobe(dl_mp4)
        videos = [s for s in probe["streams"] if s["codec_type"] == "video"]
        audios = [s for s in probe["streams"] if s["codec_type"] == "audio"]
        assert len(videos) == 1 and len(audios) == 1
        assert videos[0]["codec_name"] == "h264"
        assert videos[0]["width"] == 1080 and videos[0]["height"] == 1920
        assert videos[0]["pix_fmt"] == "yuv420p"
        assert audios[0]["codec_name"] == "aac"
        dur_ms = round(float(probe["format"]["duration"]) * 1000)
        assert abs(dur_ms - clip["duration_ms"]) <= 150
        # Verify audible non-silent audio track.
        assert _audio_mean_volume_db(dl_mp4) > -40.0

        # Verify burned-in captions alter pixels in the caption band compared to the dark 0x162447 background.
        frame_png = _extract_frame(dl_mp4, 2.5, tmp_path / f"frame_{clip['clip_index']}.png")
        img = Image.open(frame_png).convert("RGB")
        assert img.size == (1080, 1920)
        band = img.crop((80, int(1920 * 0.65), 1000, int(1920 * 0.88)))
        raw_rgb = band.tobytes()
        bright_pixels = sum(1 for idx in range(0, len(raw_rgb), 3) if raw_rgb[idx] > 180 and raw_rgb[idx + 1] > 170)
        assert bright_pixels > 500, f"expected burned-in captions in frame, got only {bright_pixels} bright pixels"

        srt_resp = client.get(links["captions.srt"])
        assert srt_resp.status_code == 200 and "00:00:0" in srt_resp.text

    # Dashboard list endpoints return clips sorted by score descending.
    listed = client.get(f"/v1/clips?upload_id={up['id']}", headers=headers)
    assert listed.status_code == 200, listed.text
    listed_data = listed.json()
    assert listed_data["total"] == 2
    assert [c["score"] for c in listed_data["clips"]] == scores
    assert [c["job_id"] for c in listed_data["clips"]] == [c["job_id"] for c in batch["clips"]]

    fetched = client.get(f"/v1/clips/{batch['batch_id']}", headers=headers)
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["batch_id"] == batch["batch_id"]
    assert [c["score"] for c in fetched.json()["clips"]] == scores

    # Account quota reflects exact produced clip render seconds (NOT 75s source length).
    acct = client.get("/v1/account", headers=headers)
    assert acct.status_code == 200
    used_s = acct.json()["usage"]["render_seconds_used"]
    expected_s = sum(c["render_seconds"] for c in batch["clips"])
    assert used_s == expected_s
    assert used_s < 75


@needs_ffmpeg
def test_60_minute_source_on_free_plan_rejected_with_429(client, make_tenant, data_dir, tmp_path, monkeypatch):
    """Acceptance #3: a 60-min (3600s) source on the free plan is rejected with HTTP 429."""
    enqueued = []
    monkeypatch.setattr("video_studio.worker.enqueue", lambda jid: enqueued.append(jid))
    tenant_id, headers = make_tenant("magic-free-60m", plan="free")
    tid = uuid.UUID(tenant_id)
    uid = uuid.uuid4()
    src = ingest.source_path(data_dir, tid, uid)
    _synth_landscape_mp4(src, duration_s=20.0)
    with session_scope() as db:
        db.add(
            Upload(
                id=uid,
                tenant_id=tid,
                filename="podcast_60min.mp4",
                content_type="video/mp4",
                size_bytes=src.stat().st_size,
                received_bytes=src.stat().st_size,
                status=UploadStatus.READY,
                container="mov",
                duration_ms=3_600_000,  # 60 minutes
                width=1920,
                height=1080,
                has_audio=True,
                completed_at=utcnow(),
            )
        )

    r = client.post(
        "/v1/clips",
        json={"upload_id": str(uid), "count": 3, "min_seconds": 15, "max_seconds": 30, "srt": THREE_CHAPTER_SRT},
        headers=headers,
    )
    assert r.status_code == 429, r.text
    assert "free" in r.text.lower() or "limit" in r.text.lower()
    assert enqueued == []


@needs_ffmpeg
def test_monthly_quota_and_per_clip_limit_rejected_with_429(client, make_tenant, tmp_path, monkeypatch):
    """Monthly render quota exhausted or per-clip cap exceeded returns 429 (with Retry-After for monthly quota)."""
    enqueued = []
    monkeypatch.setattr("video_studio.worker.enqueue", lambda jid: enqueued.append(jid))
    tenant_id, headers = make_tenant("magic-free-budget", plan="free")
    src_mp4 = _synth_landscape_mp4(tmp_path / "src_75s.mp4", duration_s=75.0)
    up = _upload_video(client, headers, src_mp4, filename="free_ok.mp4")

    # Spend 285s of the free plan's 300s monthly render quota so 2x21s=42s exceeds budget.
    with session_scope() as db:
        db.add(
            Job(
                tenant_id=uuid.UUID(tenant_id),
                topic="earlier video",
                status=JobStatus.SUCCEEDED,
                result={"duration_ms": 285_000},
                finished_at=utcnow(),
            )
        )

    r = client.post(
        "/v1/clips",
        json={"upload_id": up["id"], "count": 2, "min_seconds": 15, "max_seconds": 25, "srt": THREE_CHAPTER_SRT},
        headers=headers,
    )
    assert r.status_code == 429, r.text
    assert "Retry-After" in r.headers
    assert enqueued == []


@needs_ffmpeg
def test_tenant_isolation_returns_404_for_every_magic_clips_resource(client, make_tenant, tmp_path, monkeypatch):
    """Acceptance #4: another tenant's key gets 404 for every Magic Clips resource."""
    enqueued = []
    monkeypatch.setattr("video_studio.worker.enqueue", lambda jid: enqueued.append(jid))
    _, owner = make_tenant("clips-owner", plan="pro")
    _, intruder = make_tenant("clips-intruder", plan="pro")

    src_mp4 = _synth_landscape_mp4(tmp_path / "owner_75s.mp4", duration_s=75.0)
    up = _upload_video(client, owner, src_mp4, filename="private.mp4")

    # Intruder cannot create clips from owner's upload -> 404.
    r_create = client.post(
        "/v1/clips",
        json={"upload_id": up["id"], "count": 2, "min_seconds": 15, "max_seconds": 25, "srt": THREE_CHAPTER_SRT},
        headers=intruder,
    )
    assert r_create.status_code == 404, r_create.text

    # Owner creates a Magic Clips batch.
    created = client.post(
        "/v1/clips",
        json={"upload_id": up["id"], "count": 2, "min_seconds": 15, "max_seconds": 25, "srt": THREE_CHAPTER_SRT},
        headers=owner,
    )
    assert created.status_code == 202, created.text
    batch = created.json()
    batch_id = batch["batch_id"]
    child_job_id = batch["clips"][0]["job_id"]

    # Intruder gets 404 on every resource endpoint.
    assert client.get(f"/v1/clips/{batch_id}", headers=intruder).status_code == 404
    assert client.get(f"/v1/clips?upload_id={up['id']}", headers=intruder).status_code == 404
    assert client.get(f"/v1/clips?batch_id={batch_id}", headers=intruder).status_code == 404
    assert client.get(f"/v1/jobs/{child_job_id}", headers=intruder).status_code == 404
    assert client.get(f"/v1/jobs/{child_job_id}/files", headers=intruder).status_code == 404

    # Intruder's own unfiltered list does not leak owner's clips.
    own_list = client.get("/v1/clips", headers=intruder)
    assert own_list.status_code == 200
    assert own_list.json() == {"clips": [], "total": 0}


@needs_ffmpeg
def test_post_clips_supports_segments_and_transcriber_hook_and_negative_validation(
    client, make_tenant, tmp_path, monkeypatch
):
    """Supports structured segments, injectable ASR transcriber, and returns 401/409/422 on bad inputs."""
    enqueued = []
    monkeypatch.setattr("video_studio.worker.enqueue", lambda jid: enqueued.append(jid))
    _, headers = make_tenant("clips-validation", plan="pro")

    # Unauthenticated -> 401
    assert client.post("/v1/clips", json={"upload_id": str(uuid.uuid4())}).status_code == 401
    assert client.get("/v1/clips").status_code == 401

    # Pending upload -> 409
    pending = client.post(
        "/v1/uploads",
        json={"filename": "pending.mp4", "size_bytes": 1024, "content_type": "video/mp4"},
        headers=headers,
    ).json()
    assert (
        client.post(
            "/v1/clips", json={"upload_id": pending["id"], "srt": THREE_CHAPTER_SRT}, headers=headers
        ).status_code
        == 409
    )

    # Validation errors -> 422
    assert (
        client.post(
            "/v1/clips",
            json={
                "upload_id": pending["id"],
                "srt": THREE_CHAPTER_SRT,
                "segments": [{"start_ms": 0, "end_ms": 20000, "text": "Both sources"}],
            },
            headers=headers,
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/clips",
            json={"upload_id": pending["id"], "min_seconds": 60, "max_seconds": 20},
            headers=headers,
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/clips",
            json={"upload_id": pending["id"], "caption_style": "does-not-exist"},
            headers=headers,
        ).status_code
        == 422
    )

    src_mp4 = _synth_landscape_mp4(tmp_path / "seg_30s.mp4", duration_s=30.0)
    up = _upload_video(client, headers, src_mp4, filename="seg_30s.mp4")

    # Segments path
    r_seg = client.post(
        "/v1/clips",
        json={
            "upload_id": up["id"],
            "count": 1,
            "min_seconds": 15,
            "max_seconds": 25,
            "caption_style": "pop",
            "segments": [
                {"start_ms": 0, "end_ms": 5000, "text": "Why do 90% of teams miss this secret?"},
                {"start_ms": 5000, "end_ms": 22000, "text": "Never ignore pacing because your audience leaves fast!"},
            ],
        },
        headers=headers,
    )
    assert r_seg.status_code == 202, r_seg.text
    assert r_seg.json()["clip_count"] == 1
    assert r_seg.json()["clips"][0]["caption_style"] == "pop"

    # Injectable transcriber path (no srt/segments sent)
    class _FakeTranscriber:
        def transcribe_words(self, wav_path: Path, *, language: str | None = "en") -> list[Word]:
            assert wav_path.is_file() and wav_path.stat().st_size > 44
            return [
                Word("Why", 0, 1000),
                Word("do", 1000, 2000),
                Word("creators", 2000, 4000),
                Word("fail?", 4000, 6000),
                Word("Never", 6000, 9000),
                Word("skip", 9000, 12000),
                Word("this", 12000, 15000),
                Word("secret!", 15000, 21000),
            ]

    monkeypatch.setattr("video_studio.clips_api._get_transcriber", lambda: _FakeTranscriber())
    r_asr = client.post(
        "/v1/clips",
        json={"upload_id": up["id"], "count": 1, "min_seconds": 15, "max_seconds": 25},
        headers=headers,
    )
    assert r_asr.status_code == 202, r_asr.text
    assert r_asr.json()["clip_count"] == 1
    assert any("question" in r for r in r_asr.json()["clips"][0]["reasons"])


@needs_ffmpeg
def test_mcp_magic_clips_tools_and_tenant_isolation(client, make_tenant, tmp_path, monkeypatch):
    """MCP tools create_magic_clips, list_magic_clips, and get_magic_clips_batch route through REST + enforce 404."""
    pytest.importorskip("mcp")
    from tests.test_mcp_server import _call, _json, _server

    monkeypatch.setattr("video_studio.worker.enqueue", lambda _jid: None)
    _, owner = make_tenant("mcp-clips-owner", plan="pro")
    _, other = make_tenant("mcp-clips-other", plan="pro")

    src_mp4 = _synth_landscape_mp4(tmp_path / "mcp_75s.mp4", duration_s=75.0)
    up = _upload_video(client, owner, src_mp4, filename="mcp_long.mp4")

    owner_srv = _server(client, owner)
    other_srv = _server(client, other)

    created = _json(
        _call(
            owner_srv,
            "create_magic_clips",
            upload_id=up["id"],
            count=2,
            min_seconds=15,
            max_seconds=25,
            srt=THREE_CHAPTER_SRT,
        )
    )
    assert created["clip_count"] == 2
    batch_id = created["batch_id"]

    listed = _json(_call(owner_srv, "list_magic_clips", upload_id=up["id"]))
    assert listed["total"] == 2
    assert listed["clips"][0]["score"] >= listed["clips"][1]["score"]

    fetched = _json(_call(owner_srv, "get_magic_clips_batch", batch_id=batch_id))
    assert fetched["batch_id"] == batch_id

    denied = _call(other_srv, "get_magic_clips_batch", batch_id=batch_id)
    assert denied.isError and "404" in denied.content[0].text
    client.headers.pop("Authorization", None)
