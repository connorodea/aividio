from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import uuid
import wave
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from video_studio import clips, ingest, quotas
from video_studio.db import Base, Batch, Job, Tenant, Upload, UploadStatus, utcnow
from video_studio.edit_ops import Word
from video_studio.magic_clips import (
    MAX_LONG_SOURCE_SECONDS,
    MagicClipsNotFoundError,
    MagicClipsQuotaExceededError,
    _scrubbed_env,
    check_magic_clips_quota,
    list_magic_clips_for_parent,
    plan_magic_clips_batch,
    render_magic_clips_batch,
    resolve_tenant_magic_clips_batch,
)
from video_studio.timeline import Timeline

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe required",
)


def _sentence_words(sentence: str, start_ms: int, end_ms: int) -> list[Word]:
    tokens = sentence.split()
    total = end_ms - start_ms
    step = total // len(tokens)
    out: list[Word] = []
    for idx, tok in enumerate(tokens):
        w_start = start_ms + idx * step
        w_end = end_ms if idx + 1 == len(tokens) else w_start + max(80, step - 40)
        out.append(Word(tok, w_start, w_end))
    return out


def _synth_three_chapter_landscape_mp4(out_path: Path) -> Path:
    """Synthesize a 75.0s 1920x1080@30fps landscape MP4 with 3 color chapters + audible AAC."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    filter_complex = (
        "color=c=0x1b3b4b:s=1920x1080:r=30:d=25.0[v0];"
        "color=c=0x162447:s=1920x1080:r=30:d=25.0[v1];"
        "color=c=0x3b1c32:s=1920x1080:r=30:d=25.0[v2];"
        "[v0][v1][v2]concat=n=3:v=1:a=0[vout]"
    )
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-filter_complex",
        filter_complex,
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:sample_rate=44100:duration=75.0",
        "-map",
        "[vout]",
        "-map",
        "0:a:0",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "20",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-f",
        "mp4",
        str(out_path),
    ]
    subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL)
    return out_path


def _synth_short_landscape_mp4(out_path: Path, duration_s: float = 22.0, hex_color: str = "0x162447") -> Path:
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
        f"color=c={hex_color}:s=1920x1080:r=30:d={duration_s:.3f}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=330:sample_rate=44100:duration={duration_s:.3f}",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "20",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-f",
        "mp4",
        str(out_path),
    ]
    subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL)
    return out_path


def _decode_frame(video_path: Path, ts_s: float, out_png: Path) -> Image.Image:
    out_png.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-ss",
            f"{ts_s:.3f}",
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            str(out_png),
        ],
        check=True,
        stdin=subprocess.DEVNULL,
    )
    with Image.open(out_png) as im:
        return im.convert("RGB")


def _make_session() -> Session:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return Session(engine)


def _register_upload(
    session: Session,
    storage_root: Path,
    tenant_id: uuid.UUID,
    src_builder,
    *,
    duration_ms: int,
    deleted: bool = False,
    status: UploadStatus = UploadStatus.READY,
) -> Upload:
    upload_id = uuid.uuid4()
    src = ingest.source_path(storage_root, tenant_id, upload_id)
    src_builder(src)
    digest = hashlib.sha256(src.read_bytes()).hexdigest()
    row = Upload(
        id=upload_id,
        tenant_id=tenant_id,
        filename="long_podcast.mp4",
        content_type="video/mp4",
        size_bytes=src.stat().st_size,
        received_bytes=src.stat().st_size,
        status=status,
        container="mov",
        duration_ms=duration_ms,
        width=1920,
        height=1080,
        has_audio=True,
        sha256=digest,
        completed_at=utcnow(),
        deleted_at=utcnow() if deleted else None,
    )
    session.add(row)
    session.commit()
    return row


def _build_three_chapter_words() -> list[Word]:
    words: list[Word] = []
    # Segment A (1.0s - 21.0s = 20.0s): plain low-hook equipment checklist
    words += _sentence_words(
        "Today we review standard studio equipment settings and routine camera calibration checklists.",
        1000,
        11000,
    )
    words += _sentence_words(
        "Each microphone cable sits neatly beside the desktop monitor during afternoon sessions.",
        11200,
        21000,
    )
    # Segment B (27.5s - 48.5s = 21.0s): top hook (question + 93 + hook words + emotion/contrast)
    words += _sentence_words(
        "Why do 93 percent of creators make this shocking secret mistake every single week, "
        "and how can you stop that painful disaster today?",
        27500,
        38000,
    )
    words += _sentence_words(
        "Instead of guessing blindly, you test clear story hooks until your audience stays excited.",
        38200,
        48500,
    )
    # Segment C (54.0s - 74.0s = 20.0s): runner-up medium hook (number 3 + how)
    words += _sentence_words(
        "How 3 simple daily habits changed your entire creative workflow forever and saved hours.",
        54000,
        64500,
    )
    words += _sentence_words(
        "You batch your recordings once on Monday so your publishing calendar stays consistent.",
        64700,
        74000,
    )
    return words


def test_quota_admission_60min_free_429_and_clip_only_render_seconds() -> None:
    assert MAX_LONG_SOURCE_SECONDS == {"free": 900, "pro": 3600, "business": 10800}
    now = datetime(2026, 11, 11, 14, 0, tzinfo=UTC)
    usage = quotas.Usage(period_start=date(2026, 11, 1), render_seconds_used=50, jobs_running=0)
    two_clips = [
        clips.Clip(start_ms=120_000, end_ms=142_000, score=9.5, text="Why 93?", reasons=("hook:question",)),
        clips.Clip(start_ms=600_000, end_ms=621_500, score=7.2, text="How 3.", reasons=("hook:number(3)",)),
    ]

    # 60-minute (3,600,000 ms) source on free plan (900s cap) MUST raise 429
    with pytest.raises(MagicClipsQuotaExceededError) as free_60m_exc:
        check_magic_clips_quota(
            quotas.PLANS["free"],
            usage,
            source_duration_ms=3_600_000,
            selected_clips=two_clips,
            now=now,
        )
    assert free_60m_exc.value.status_code == 429
    assert "900" in free_60m_exc.value.reason or "free" in free_60m_exc.value.reason

    # Same 60-minute source on pro plan (3600s cap) succeeds and charges ONLY produced clips (22s + 22s = 44s)!
    charged_s, next_usage = check_magic_clips_quota(
        quotas.PLANS["pro"],
        usage,
        source_duration_ms=3_600_000,
        selected_clips=two_clips,
        now=now,
    )
    assert charged_s == 44
    assert next_usage.render_seconds_used == 50 + 44

    # 61-minute source exceeds pro (3600s) -> 429, but succeeds on business (10800s)
    with pytest.raises(MagicClipsQuotaExceededError) as pro_61m_exc:
        check_magic_clips_quota(
            quotas.PLANS["pro"],
            usage,
            source_duration_ms=3_660_000,
            selected_clips=two_clips,
            now=now,
        )
    assert pro_61m_exc.value.status_code == 429

    biz_charged, _ = check_magic_clips_quota(
        quotas.PLANS["business"],
        usage,
        source_duration_ms=3_660_000,
        selected_clips=two_clips,
        now=now,
    )
    assert biz_charged == 44

    # Concurrency limit reached -> 429 with retry_after_s = 30
    busy_usage = quotas.Usage(period_start=date(2026, 11, 1), render_seconds_used=10, jobs_running=1)
    with pytest.raises(MagicClipsQuotaExceededError) as conc_exc:
        check_magic_clips_quota(
            quotas.PLANS["free"],
            busy_usage,
            source_duration_ms=300_000,
            selected_clips=two_clips,
            now=now,
        )
    assert conc_exc.value.status_code == 429
    assert conc_exc.value.retry_after_s == quotas.CONCURRENCY_RETRY_S

    # Individual clip > plan.max_video_seconds (65s > 60s on free) -> 429
    overlong_clip = [clips.Clip(start_ms=10_000, end_ms=75_000, score=5.0, text="Long.", reasons=())]
    with pytest.raises(MagicClipsQuotaExceededError) as clip_cap_exc:
        check_magic_clips_quota(
            quotas.PLANS["free"],
            usage,
            source_duration_ms=300_000,
            selected_clips=overlong_clip,
            now=now,
        )
    assert clip_cap_exc.value.status_code == 429

    # Monthly render quota exceeded -> 429 with positive retry_after_s until next billing period
    near_cap_usage = quotas.Usage(period_start=date(2026, 11, 1), render_seconds_used=280, jobs_running=0)
    with pytest.raises(MagicClipsQuotaExceededError) as monthly_exc:
        check_magic_clips_quota(
            quotas.PLANS["free"],
            near_cap_usage,
            source_duration_ms=300_000,
            selected_clips=two_clips,
            now=now,
        )
    assert monthly_exc.value.status_code == 429
    assert monthly_exc.value.retry_after_s is not None and monthly_exc.value.retry_after_s > 0

    # Naive datetime rejected
    with pytest.raises(ValueError):
        check_magic_clips_quota(
            quotas.PLANS["pro"],
            usage,
            source_duration_ms=60_000,
            selected_clips=two_clips,
            now=datetime(2026, 11, 11, 14, 0),
        )


@needs_ffmpeg
def test_long_video_to_vertical_captioned_shorts_ranked_by_score_and_pixel_verified(tmp_path: Path) -> None:
    storage_root = tmp_path / "storage"
    session = _make_session()
    tenant = Tenant(id=uuid.uuid4(), name="Podcast Creator", plan="pro")
    session.add(tenant)
    session.commit()

    upload = _register_upload(
        session,
        storage_root,
        tenant.id,
        _synth_three_chapter_landscape_mp4,
        duration_ms=75_000,
    )
    batch = Batch(id=uuid.uuid4(), tenant_id=tenant.id, name="Episode 42 Shorts", template="bold")
    session.add(batch)
    session.commit()

    wav_checks: list[tuple[int, int, int]] = []
    scripted_words = _build_three_chapter_words()

    class DeterministicTranscriber:
        def transcribe_words(self, wav_path: Path, *, language: str | None = "en") -> list[Word]:
            with wave.open(str(wav_path), "rb") as wf:
                wav_checks.append((wf.getframerate(), wf.getnchannels(), wf.getsampwidth()))
            return scripted_words

    usage = quotas.Usage(period_start=date(2026, 11, 1), render_seconds_used=100, jobs_running=0)
    now = datetime(2026, 11, 11, 14, 0, tzinfo=UTC)

    batch_res = render_magic_clips_batch(
        storage_root=storage_root,
        tenant_id=tenant.id,
        upload_id=upload.id,
        batch_id=batch.id,
        plan=quotas.PLANS["pro"],
        usage=usage,
        now=now,
        min_s=18,
        max_s=26,
        count=2,
        transcriber=DeterministicTranscriber(),
        session=session,
    )

    # Verify 16 kHz mono s16le WAV extraction invoked transcriber
    assert wav_checks == [(16000, 1, 2)]

    # Verify quota counted ONLY produced clips (21s + 20s = 41s), NOT 75s long source!
    assert batch_res.planned_render_seconds == 41
    assert batch_res.updated_usage.render_seconds_used == 141
    assert len(batch_res.clips) == 2

    # Verify dashboard listing sorted strictly by score descending (Segment B @ 27.5s before Segment C @ 54.0s)
    listed = list_magic_clips_for_parent(
        storage_root,
        tenant.id,
        upload.id,
        batch_id=batch.id,
        session=session,
    )
    listed_all = list_magic_clips_for_parent(
        storage_root,
        tenant.id,
        upload.id,
        session=session,
    )
    assert [c.child_job_id for c in listed_all] == [c.child_job_id for c in listed]
    assert len(listed) == 2
    top_clip, runner_up = listed[0], listed[1]
    assert top_clip.score > runner_up.score
    assert (top_clip.start_ms, top_clip.end_ms) == (27_500, 48_500)
    assert (runner_up.start_ms, runner_up.end_ms) == (54_000, 74_000)
    assert "hook:question" in top_clip.reasons
    assert "hook:number(93)" in top_clip.reasons
    assert any(r.startswith("hook:word(") for r in top_clip.reasons)
    assert top_clip.virality["total"] > runner_up.virality["total"]
    assert top_clip.title.startswith("Why do 93")

    for child in listed:
        assert child.output_mp4_path.is_file()
        assert child.srt_path.is_file()
        assert child.timeline_path.is_file()
        assert child.verify_json_path.is_file()

        # Shifted SRT starts at 00:00:00
        srt_content = child.srt_path.read_text(encoding="utf-8")
        assert "00:00:00," in srt_content

        # Validated canonical Timeline with customer-owned upload provenance
        tl = Timeline.model_validate_json(child.timeline_path.read_text(encoding="utf-8"))
        assert (tl.width, tl.height, tl.fps) == (1080, 1920, 30)
        assert abs(tl.duration_ms - child.duration_ms) <= 50
        for asset in tl.assets:
            assert asset.provenance.source == "upload"
            assert asset.provenance.license == "customer-owned"
            assert asset.provenance.upload_id == str(upload.id)

        verify = json.loads(child.verify_json_path.read_text(encoding="utf-8"))
        assert verify["width"] == 1080 and verify["height"] == 1920
        assert verify["video_codec"] == "h264" and verify["audio_codec"] == "aac"
        assert abs(verify["duration_ms"] - child.duration_ms) <= 150
        assert verify["render_seconds"] == child.render_seconds
        assert verify["score"] == pytest.approx(child.score)

    # Pixel-verify burned-in captions on top_clip (Segment B, Deep Cobalt 0x162447 -> RGB ~22, 36, 71)
    cap_frame = _decode_frame(top_clip.output_mp4_path, 1.5, tmp_path / "top_clip_t1p5.png")
    upper_r, upper_g, upper_b = cap_frame.getpixel((540, 320))
    assert upper_r < 55 and upper_g < 65 and upper_b > upper_r + 18

    # Scan lower caption band (x=220..860, y=1360..1560) for bright glyph pixels & dark box contrast
    band_lumas = [max(cap_frame.getpixel((x, y))) for y in range(1380, 1540, 4) for x in range(220, 860, 4)]
    assert max(band_lumas) > 215  # crisp white/gold caption text burned into frame
    assert min(band_lumas) < 35  # dark caption backing / stroke contrast


@needs_ffmpeg
def test_srt_planning_mode_without_asr(tmp_path: Path) -> None:
    storage_root = tmp_path / "storage"
    session = _make_session()
    tenant = Tenant(id=uuid.uuid4(), name="SRT Tenant", plan="pro")
    session.add(tenant)
    session.commit()

    upload = _register_upload(
        session,
        storage_root,
        tenant.id,
        lambda p: _synth_short_landscape_mp4(p, duration_s=24.0),
        duration_ms=24_000,
    )
    batch = Batch(id=uuid.uuid4(), tenant_id=tenant.id, name="SRT Batch", template="bold")
    session.add(batch)
    session.commit()

    srt_text = (
        "1\n00:00:01,000 --> 00:00:11,000\n"
        "Why do 87 percent of founders overlook this secret onboarding mistake every quarter?\n\n"
        "2\n00:00:11,200 --> 00:00:21,500\n"
        "You fix retention fast when every new user reaches value inside three minutes.\n"
    )
    ctx = resolve_tenant_magic_clips_batch(
        storage_root,
        tenant.id,
        upload.id,
        batch.id,
        session=session,
    )
    planned, _cues = plan_magic_clips_batch(
        ctx,
        min_s=15,
        max_s=23,
        count=1,
        srt_text=srt_text,
    )
    assert len(planned) == 1
    assert "hook:question" in planned[0].reasons
    assert "hook:number(87)" in planned[0].reasons


@needs_ffmpeg
def test_tenant_isolation_404_and_symlink_confinement_and_env_scrub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage_root = tmp_path / "storage"
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir(parents=True, exist_ok=True)
    secret_mp4 = _synth_short_landscape_mp4(outside_dir / "secret.mp4", duration_s=18.0)

    session = _make_session()
    tenant_a = Tenant(id=uuid.uuid4(), name="Tenant A", plan="pro")
    tenant_b = Tenant(id=uuid.uuid4(), name="Tenant B", plan="pro")
    session.add_all([tenant_a, tenant_b])
    session.commit()

    upload_a = _register_upload(
        session,
        storage_root,
        tenant_a.id,
        lambda p: _synth_short_landscape_mp4(p, duration_s=20.0),
        duration_ms=20_000,
    )
    upload_b = _register_upload(
        session,
        storage_root,
        tenant_b.id,
        lambda p: _synth_short_landscape_mp4(p, duration_s=20.0),
        duration_ms=20_000,
    )
    deleted_upload_a = _register_upload(
        session,
        storage_root,
        tenant_a.id,
        lambda p: _synth_short_landscape_mp4(p, duration_s=20.0),
        duration_ms=20_000,
        deleted=True,
    )
    pending_upload_a = _register_upload(
        session,
        storage_root,
        tenant_a.id,
        lambda p: _synth_short_landscape_mp4(p, duration_s=20.0),
        duration_ms=20_000,
        status=UploadStatus.PENDING,
    )

    batch_a = Batch(id=uuid.uuid4(), tenant_id=tenant_a.id, name="Batch A", template="bold")
    batch_b = Batch(id=uuid.uuid4(), tenant_id=tenant_b.id, name="Batch B", template="bold")
    session.add_all([batch_a, batch_b])
    session.commit()

    def _assert_404(fn, *args, **kwargs) -> None:
        with pytest.raises(MagicClipsNotFoundError) as exc:
            fn(*args, **kwargs)
        assert exc.value.status_code == 404

    # Cross-tenant upload_id, cross-tenant batch_id, deleted/pending upload, missing upload, traversal IDs
    _assert_404(resolve_tenant_magic_clips_batch, storage_root, tenant_a.id, upload_b.id, batch_a.id, session=session)
    _assert_404(resolve_tenant_magic_clips_batch, storage_root, tenant_a.id, upload_a.id, batch_b.id, session=session)
    _assert_404(
        resolve_tenant_magic_clips_batch,
        storage_root,
        tenant_a.id,
        deleted_upload_a.id,
        batch_a.id,
        session=session,
    )
    _assert_404(
        resolve_tenant_magic_clips_batch,
        storage_root,
        tenant_a.id,
        pending_upload_a.id,
        batch_a.id,
        session=session,
    )
    _assert_404(
        resolve_tenant_magic_clips_batch,
        storage_root,
        tenant_a.id,
        uuid.uuid4(),
        batch_a.id,
        session=session,
    )
    for bad_id in ("../escape", "nested/id", "bad\x00id", "not-a-uuid"):
        _assert_404(resolve_tenant_magic_clips_batch, storage_root, tenant_a.id, bad_id, batch_a.id, session=session)
        _assert_404(resolve_tenant_magic_clips_batch, storage_root, tenant_a.id, upload_a.id, bad_id, session=session)

    # Cross-tenant list_magic_clips_for_parent -> 404
    _assert_404(
        list_magic_clips_for_parent,
        storage_root,
        tenant_a.id,
        upload_b.id,
        batch_id=batch_b.id,
        session=session,
    )
    _assert_404(
        list_magic_clips_for_parent,
        storage_root,
        tenant_a.id,
        upload_a.id,
        batch_id=uuid.uuid4(),
        session=session,
    )

    # Symlinked batch_dir -> 404
    sym_batch = Batch(id=uuid.uuid4(), tenant_id=tenant_a.id, name="Sym Batch", template="bold")
    session.add(sym_batch)
    session.commit()
    sym_batch_dir = storage_root / "tenants" / str(tenant_a.id) / "batches" / str(sym_batch.id)
    sym_batch_dir.parent.mkdir(parents=True, exist_ok=True)
    sym_batch_dir.symlink_to(outside_dir)
    _assert_404(
        resolve_tenant_magic_clips_batch,
        storage_root,
        tenant_a.id,
        upload_a.id,
        sym_batch.id,
        session=session,
    )
    sym_batch_dir.unlink()

    # Symlinked upload source -> 404
    sym_up_id = uuid.uuid4()
    sym_up_src = ingest.source_path(storage_root, tenant_a.id, sym_up_id)
    sym_up_src.parent.mkdir(parents=True, exist_ok=True)
    sym_up_src.symlink_to(secret_mp4)
    session.add(
        Upload(
            id=sym_up_id,
            tenant_id=tenant_a.id,
            filename="sym.mp4",
            content_type="video/mp4",
            size_bytes=secret_mp4.stat().st_size,
            received_bytes=secret_mp4.stat().st_size,
            status=UploadStatus.READY,
            container="mov",
            duration_ms=18_000,
            width=1920,
            height=1080,
            has_audio=True,
            sha256="b" * 64,
            completed_at=utcnow(),
        )
    )
    session.commit()
    _assert_404(
        resolve_tenant_magic_clips_batch,
        storage_root,
        tenant_a.id,
        sym_up_id,
        batch_a.id,
        session=session,
    )
    sym_up_src.unlink()

    # Cross-tenant child_job_id & symlinked child_job_dir -> 404
    foreign_job = Job(id=uuid.uuid4(), tenant_id=tenant_b.id, topic="Foreign child")
    session.add(foreign_job)
    session.commit()
    sample_srt = (
        "1\n00:00:01,000 --> 00:00:18,000\nWhy do 90 percent of teams miss this secret deadline mistake today?\n"
    )
    _assert_404(
        render_magic_clips_batch,
        storage_root=storage_root,
        tenant_id=tenant_a.id,
        upload_id=upload_a.id,
        batch_id=batch_a.id,
        plan=quotas.PLANS["pro"],
        usage=quotas.Usage(period_start=date(2026, 11, 1)),
        now=datetime(2026, 11, 11, 14, 0, tzinfo=UTC),
        min_s=15,
        max_s=19,
        count=1,
        srt_text=sample_srt,
        child_job_ids=[foreign_job.id],
        session=session,
    )

    sym_child_id = uuid.uuid4()
    sym_child_dir = storage_root / "tenants" / str(tenant_a.id) / "jobs" / str(sym_child_id)
    sym_child_dir.parent.mkdir(parents=True, exist_ok=True)
    sym_child_dir.symlink_to(outside_dir)
    _assert_404(
        render_magic_clips_batch,
        storage_root=storage_root,
        tenant_id=tenant_a.id,
        upload_id=upload_a.id,
        batch_id=batch_a.id,
        plan=quotas.PLANS["pro"],
        usage=quotas.Usage(period_start=date(2026, 11, 1)),
        now=datetime(2026, 11, 11, 14, 0, tzinfo=UTC),
        min_s=15,
        max_s=19,
        count=1,
        srt_text=sample_srt,
        child_job_ids=[sym_child_id],
        session=session,
    )
    sym_child_dir.unlink()

    # Subprocess environment scrub check
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-value")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret-value")
    monkeypatch.setenv("DATABASE_URL", "postgresql://secret")
    scrubbed = _scrubbed_env()
    assert "OPENAI_API_KEY" not in scrubbed
    assert "ANTHROPIC_API_KEY" not in scrubbed
    assert "DATABASE_URL" not in scrubbed
    assert set(scrubbed).issubset({"PATH", "TMPDIR", "LANG", "LC_ALL", "HOME"})
    assert os.environ.get("OPENAI_API_KEY") == "sk-secret-value"
