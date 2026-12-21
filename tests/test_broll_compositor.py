from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from video_studio import asset_library, ingest
from video_studio.broll_compositor import (
    BrollInsertSpec,
    BrollResourceNotFoundError,
    ProceduralBrollProvider,
    _scrubbed_env,
    build_broll_timeline,
    normalize_broll_layout,
    plan_broll_inserts,
    render_uploaded_footage_with_broll,
    resolve_broll_assets,
    resolve_tenant_broll_job,
)
from video_studio.db import Base, Job, JobStatus, Tenant, Upload, UploadStatus, utcnow
from video_studio.edit_ops import Word
from video_studio.providers.base import MediaResult
from video_studio.timeline import Caption, CaptionWord, Provenance, Timeline

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe required",
)


def _words(text: str, step_ms: int = 380, start_ms: int = 100) -> list[Word]:
    out: list[Word] = []
    for idx, tok in enumerate(text.split()):
        w_start = start_ms + idx * step_ms
        out.append(Word(tok, w_start, w_start + step_ms - 40))
    return out


def _synth_video(
    out_path: Path,
    *,
    hex_color: str,
    duration_s: float,
    width: int = 1080,
    height: int = 1920,
    fps: int = 30,
    with_audio: bool = True,
) -> Path:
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
        f"color=c={hex_color}:s={width}x{height}:r={fps}:d={duration_s:.3f}",
    ]
    if with_audio:
        cmd += [
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate=44100:duration={duration_s:.3f}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
        ]
    else:
        cmd += [
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
        ]
    cmd += ["-f", "mp4", str(out_path)]
    subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL)
    return out_path


def _decode_rgb_frame(video_path: Path, timestamp_s: float, out_png: Path) -> Image.Image:
    out_png.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-ss",
            f"{timestamp_s:.3f}",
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


def _sample_patch_rgb(img: Image.Image, cx: int, cy: int, radius: int = 6) -> tuple[float, float, float]:
    rs: list[int] = []
    gs: list[int] = []
    bs: list[int] = []
    for dy in range(-radius, radius + 1):
        for dx in range(-radius, radius + 1):
            r, g, b = img.getpixel((cx + dx, cy + dy))
            rs.append(r)
            gs.append(g)
            bs.append(b)
    n = len(rs)
    return sum(rs) / n, sum(gs) / n, sum(bs) / n


def _make_session() -> Session:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return Session(engine)


def _register_ready_upload(
    session: Session,
    storage_root: Path,
    tenant_id: uuid.UUID,
    *,
    hex_color: str,
    duration_s: float,
    with_audio: bool = True,
    deleted: bool = False,
    status: UploadStatus = UploadStatus.READY,
) -> Upload:
    upload_id = uuid.uuid4()
    src = ingest.source_path(storage_root, tenant_id, upload_id)
    _synth_video(src, hex_color=hex_color, duration_s=duration_s, with_audio=with_audio)
    digest = hashlib.sha256(src.read_bytes()).hexdigest()
    row = Upload(
        id=upload_id,
        tenant_id=tenant_id,
        filename="footage.mp4",
        content_type="video/mp4",
        size_bytes=src.stat().st_size,
        received_bytes=src.stat().st_size,
        status=status,
        container="mov",
        duration_ms=round(duration_s * 1000),
        width=1080,
        height=1920,
        has_audio=with_audio,
        sha256=digest,
        completed_at=utcnow(),
        deleted_at=utcnow() if deleted else None,
    )
    session.add(row)
    session.commit()
    return row


def test_normalize_broll_layout_and_frequency_planning() -> None:
    assert normalize_broll_layout("cover") == "full"
    assert normalize_broll_layout(" FULL ") == "full"
    assert normalize_broll_layout("split") == "split-50"
    assert normalize_broll_layout("split_50_50") == "split-50"
    assert normalize_broll_layout("split-50") == "split-50"
    assert normalize_broll_layout("split-35") == "split-35"
    assert normalize_broll_layout("pip") == "pip-br"
    assert normalize_broll_layout("pip-br") == "pip-br"
    assert normalize_broll_layout("pip-tr") == "pip-tr"
    assert normalize_broll_layout("rounded") == "rounded"

    with pytest.raises(ValueError) as bad_layout_exc:
        normalize_broll_layout("diagonal-MARKER-991")
    assert "MARKER-991" not in str(bad_layout_exc.value)

    speech = (
        "welcome builders today our analytics platform tracks revenue retention across enterprise cohorts "
        "while automated workflows accelerate warehouse logistics and customer onboarding metrics globally "
        "giving leadership crystal clear visibility across quarterly milestones and engineering velocity"
    )
    words = _words(speech, step_ms=420, start_ms=100)
    total_ms = words[-1].end_ms + 800

    for bad_freq in (-1, 101, True):
        with pytest.raises(ValueError):
            plan_broll_inserts(words, total_ms, frequency=bad_freq)  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        plan_broll_inserts(words, 0, frequency=40)

    with pytest.raises(ValueError):
        plan_broll_inserts(words, total_ms, frequency=40, layout_cycle=())

    assert plan_broll_inserts(words, total_ms, frequency=0) == []

    low = plan_broll_inserts(words, total_ms, frequency=20, default_layout="cover")
    mid = plan_broll_inserts(words, total_ms, frequency=50, default_layout="cover")
    high = plan_broll_inserts(words, total_ms, frequency=85, default_layout="cover")
    cov_low = sum(s.end_ms - s.start_ms for s in low)
    cov_mid = sum(s.end_ms - s.start_ms for s in mid)
    cov_high = sum(s.end_ms - s.start_ms for s in high)
    assert cov_low <= cov_mid <= cov_high
    assert cov_high > cov_low

    cycled = plan_broll_inserts(
        words,
        total_ms,
        frequency=85,
        layout_cycle=("cover", "split_50_50", "pip"),
    )
    assert len(cycled) >= 3
    assert [cycled[0].layout, cycled[1].layout, cycled[2].layout] == ["full", "split-50", "pip-br"]
    assert [cycled[0].requested_layout, cycled[1].requested_layout, cycled[2].requested_layout] == [
        "cover",
        "split_50_50",
        "pip",
    ]

    manual_uid = uuid.uuid4()
    merged = plan_broll_inserts(
        words,
        total_ms,
        frequency=60,
        default_layout="cover",
        manual_inserts=[
            BrollInsertSpec(
                start_ms=3000,
                end_ms=5000,
                query="custom dashboard",
                layout="split_50_50",
                asset_upload_id=manual_uid,
            )
        ],
    )
    manual_hits = [m for m in merged if m.source_mode == "manual"]
    assert len(manual_hits) == 1
    assert manual_hits[0].layout == "split-50"
    assert manual_hits[0].requested_layout == "split_50_50"
    assert manual_hits[0].asset_upload_id == str(manual_uid)
    for item in merged:
        if item.source_mode == "auto":
            assert not (item.start_ms < 5000 + 1000 and item.end_ms + 1000 > 3000)


@needs_ffmpeg
def test_priority_chain_upload_then_tenant_library_then_stock_then_procedural(tmp_path: Path) -> None:
    storage_root = tmp_path / "storage"
    session = _make_session()
    tenant = Tenant(id=uuid.uuid4(), name="Acme Media")
    session.add(tenant)
    session.commit()

    base_upload = _register_ready_upload(session, storage_root, tenant.id, hex_color="0x121c40", duration_s=12.0)
    explicit_broll_upload = _register_ready_upload(
        session, storage_root, tenant.id, hex_color="0xeba514", duration_s=1.5, with_audio=False
    )
    job = Job(id=uuid.uuid4(), tenant_id=tenant.id, topic="Priority test", source_upload_id=base_upload.id)
    session.add(job)
    session.commit()

    # Populate tenant asset library with a matching clip for "emerald metrics" AND "explicit override"
    lib_clip_tmp = tmp_path / "scratch_emerald.mp4"
    _synth_video(lib_clip_tmp, hex_color="0x10b964", duration_s=1.2, with_audio=False)
    lib_dir = asset_library.library_dir(storage_root, tenant.id)
    asset_library.add_clip(
        lib_dir,
        "emerald-metrics.mp4",
        lib_clip_tmp.read_bytes(),
        tags=["emerald", "metrics", "explicit"],
        license="CC-BY-4.0",
        author="Acme Brand",
    )

    stock_clip_tmp = tmp_path / "scratch_magenta.mp4"
    _synth_video(stock_clip_tmp, hex_color="0xd72391", duration_s=1.2, with_audio=False)
    stock_calls: list[str] = []

    def fake_stock_fetch(query: str, index: int, out_dir: Path) -> MediaResult:
        stock_calls.append(query)
        if "magenta" in query:
            dest = out_dir / f"stock_{index}.mp4"
            shutil.copyfile(stock_clip_tmp, dest)
            return MediaResult(
                path=dest,
                kind="video",
                provenance=Provenance(
                    source="pexels",
                    license="Pexels License",
                    author="Jane Photographer",
                    url="https://pexels.example/videos/99",
                ),
            )
        raise LookupError(f"no stock clip for {query}")

    ctx = resolve_tenant_broll_job(storage_root, tenant.id, job.id, base_upload.id, session=session)
    planned = plan_broll_inserts(
        words=[],
        total_ms=12000,
        frequency=0,
        manual_inserts=[
            BrollInsertSpec(
                start_ms=1000,
                end_ms=2500,
                query="explicit metrics",
                layout="split_50_50",
                asset_upload_id=explicit_broll_upload.id,
            ),
            BrollInsertSpec(start_ms=3200, end_ms=4800, query="emerald metrics", layout="cover"),
            BrollInsertSpec(start_ms=5600, end_ms=7200, query="magenta skyline", layout="pip"),
            BrollInsertSpec(start_ms=8000, end_ms=9800, query="offline neural chart", layout="pip-tr"),
        ],
    )
    resolved = resolve_broll_assets(
        ctx,
        planned,
        storage_root=storage_root,
        session=session,
        stock_fetcher=fake_stock_fetch,
        procedural_provider=ProceduralBrollProvider(),
    )
    assert len(resolved) == 4
    assert [r.provenance.source for r in resolved] == [
        "upload",
        "tenant-library",
        "pexels",
        "procedural-broll",
    ]
    assert resolved[0].provenance.upload_id == str(explicit_broll_upload.id)
    assert resolved[1].provenance.license == "CC-BY-4.0"
    assert resolved[1].provenance.author == "Acme Brand"
    assert resolved[2].provenance.url == "https://pexels.example/videos/99"
    assert resolved[3].provenance.license == "Video-Studio-Generated"
    assert stock_calls == ["magenta skyline", "offline neural chart"]

    tl = build_broll_timeline(ctx, resolved)
    validated = Timeline.model_validate_json(tl.model_dump_json())
    assert len(validated.assets) == 6  # base_video + base_audio + 4 B-roll clips
    for ins in resolved:
        asset = validated.asset(ins.asset_id)
        assert asset.sha256 == ins.sha256
        assert asset.provenance.source == ins.provenance.source
        assert asset.provenance.license


@needs_ffmpeg
def test_end_to_end_multi_layout_render_pixel_regions_and_timeline_provenance(tmp_path: Path) -> None:
    storage_root = tmp_path / "storage"
    session = _make_session()
    tenant = Tenant(id=uuid.uuid4(), name="Studio Tenant")
    session.add(tenant)
    session.commit()

    # 9.0s dark-navy talking head (0x121c40 -> RGB 18, 28, 64) with audible 440Hz AAC track
    base_upload = _register_ready_upload(
        session, storage_root, tenant.id, hex_color="0x121c40", duration_s=9.0, with_audio=True
    )
    # Explicit upload Amber B-roll (0xeba514 -> RGB 235, 165, 20) for split-50
    amber_upload = _register_ready_upload(
        session, storage_root, tenant.id, hex_color="0xeba514", duration_s=1.2, with_audio=False
    )
    job = Job(
        id=uuid.uuid4(),
        tenant_id=tenant.id,
        topic="Multi-layout B-roll proof",
        source_upload_id=base_upload.id,
        status=JobStatus.RUNNING,
    )
    session.add(job)
    session.commit()

    # Short 1.0s Emerald clip in tenant asset library (proves seamless looping across 1.5s-3.5s = 2.0s slot!)
    emerald_tmp = tmp_path / "emerald_short.mp4"
    _synth_video(emerald_tmp, hex_color="0x10b964", duration_s=1.0, with_audio=False)
    asset_library.add_clip(
        asset_library.library_dir(storage_root, tenant.id),
        "emerald-growth.mp4",
        emerald_tmp.read_bytes(),
        tags=["emerald", "growth"],
        license="Tenant-Brand-Asset",
        author="Studio Design",
    )

    # Stock Magenta clip (0xd72391 -> RGB 215, 35, 145) for PiP bottom-right
    magenta_tmp = tmp_path / "magenta_pip.mp4"
    _synth_video(magenta_tmp, hex_color="0xd72391", duration_s=1.5, with_audio=False)

    def stock_fetch(query: str, index: int, out_dir: Path) -> MediaResult:
        dest = out_dir / f"stock_{index}.mp4"
        shutil.copyfile(magenta_tmp, dest)
        return MediaResult(
            path=dest,
            kind="video",
            provenance=Provenance(
                source="pexels",
                license="Pexels License",
                author="Alex Stock",
                url="https://pexels.example/videos/777",
            ),
        )

    captions = [
        Caption(
            text="Quarterly growth metrics",
            start_ms=200,
            duration_ms=1100,
            words=[
                CaptionWord(text="Quarterly", start_ms=200, end_ms=550),
                CaptionWord(text="growth", start_ms=550, end_ms=900),
                CaptionWord(text="metrics", start_ms=900, end_ms=1300),
            ],
        ),
        Caption(
            text="Side by side comparison",
            start_ms=4600,
            duration_ms=1400,
            words=[
                CaptionWord(text="Side", start_ms=4600, end_ms=4950),
                CaptionWord(text="by", start_ms=4950, end_ms=5250),
                CaptionWord(text="side", start_ms=5250, end_ms=5600),
                CaptionWord(text="comparison", start_ms=5600, end_ms=6000),
            ],
        ),
    ]

    result = render_uploaded_footage_with_broll(
        storage_root=storage_root,
        tenant_id=tenant.id,
        job_id=job.id,
        upload_id=base_upload.id,
        frequency=0,
        manual_inserts=[
            BrollInsertSpec(start_ms=1500, end_ms=3500, query="emerald growth", layout="cover"),
            BrollInsertSpec(
                start_ms=4500,
                end_ms=6200,
                query="amber comparison",
                layout="split_50_50",
                asset_upload_id=amber_upload.id,
            ),
            BrollInsertSpec(start_ms=7200, end_ms=8400, query="magenta callout", layout="pip"),
        ],
        captions=captions,
        session=session,
        stock_fetcher=stock_fetch,
    )

    assert result.output_path.is_file()
    assert result.timeline_path.is_file()
    assert result.manifest_path.is_file()
    assert result.verify_path.is_file()

    # Validate canonical Timeline JSON & 100% provenance coverage
    tl = Timeline.model_validate_json(result.timeline_path.read_text())
    assert (tl.width, tl.height, tl.fps) == (1080, 1920, 30)
    assert abs(tl.duration_ms - 9000) <= 50
    assert len(tl.assets) == 5  # base_video, base_audio, broll_00, broll_01, broll_02
    for a in tl.assets:
        staged_file = result.timeline_path.parent / a.path
        assert staged_file.is_file()
        assert hashlib.sha256(staged_file.read_bytes()).hexdigest() == a.sha256
        assert a.provenance.source
        assert a.provenance.license

    visual_spans = [(v.asset_id, v.start_ms, v.duration_ms) for v in tl.visuals()]
    assert ("base_video", 0, tl.duration_ms) in visual_spans
    assert ("broll_00", 1500, 2000) in visual_spans
    assert ("broll_01", 4500, 1700) in visual_spans
    assert ("broll_02", 7200, 1200) in visual_spans

    manifest = json.loads(result.manifest_path.read_text())
    assert len(manifest["inserts"]) == 3
    assert [m["layout"] for m in manifest["inserts"]] == ["full", "split-50", "pip-br"]
    assert [m["requested_layout"] for m in manifest["inserts"]] == ["cover", "split_50_50", "pip"]

    verify = json.loads(result.verify_path.read_text())
    assert verify["width"] == 1080 and verify["height"] == 1920
    assert verify["video_codec"] == "h264" and verify["audio_codec"] == "aac"
    assert abs(verify["duration_ms"] - 9000) <= 150

    frames_dir = tmp_path / "decoded_frames"
    # t=0.8s: dark-navy talking head full frame
    f_head = _decode_rgb_frame(result.output_path, 0.8, frames_dir / "t0p8.png")
    for pt in ((540, 450), (540, 1400)):
        r, g, b = _sample_patch_rgb(f_head, *pt)
        assert r < 55 and g < 65 and b > r + 20

    # t=2.5s AND t=3.2s (looped second cycle of 1.0s clip!): Emerald cover full frame
    for ts, name in ((2.5, "t2p5.png"), (3.2, "t3p2.png")):
        f_cov = _decode_rgb_frame(result.output_path, ts, frames_dir / name)
        for pt in ((540, 450), (540, 1400)):
            r, g, b = _sample_patch_rgb(f_cov, *pt)
            assert g > 135 and g > r + 70 and r < 65

    # t=5.2s: split-50 -> top half Amber, bottom half dark-navy talking head
    f_split = _decode_rgb_frame(result.output_path, 5.2, frames_dir / "t5p2.png")
    top_r, top_g, top_b = _sample_patch_rgb(f_split, 540, 450)
    bot_r, bot_g, bot_b = _sample_patch_rgb(f_split, 540, 1400)
    assert top_r > 180 and top_g > 115 and top_b < 75
    assert bot_r < 55 and bot_g < 65 and bot_b > bot_r + 18

    # t=7.8s: pip (pip-br) -> bottom-right inset (800, 1400) is Magenta, background (200, 400) is dark-navy
    f_pip = _decode_rgb_frame(result.output_path, 7.8, frames_dir / "t7p8.png")
    pip_r, pip_g, pip_b = _sample_patch_rgb(f_pip, 800, 1400)
    bg_r, bg_g, bg_b = _sample_patch_rgb(f_pip, 200, 400)
    assert pip_r > 155 and pip_b > 95 and pip_g < 85
    assert bg_r < 55 and bg_g < 65 and bg_b > bg_r + 18

    # Zero-insert pass-through job produces valid 1080x1920@30fps output + timeline + verify
    zero_job = Job(id=uuid.uuid4(), tenant_id=tenant.id, topic="Zero B-roll", source_upload_id=base_upload.id)
    session.add(zero_job)
    session.commit()
    zero_res = render_uploaded_footage_with_broll(
        storage_root=storage_root,
        tenant_id=tenant.id,
        job_id=zero_job.id,
        upload_id=base_upload.id,
        frequency=0,
        manual_inserts=[],
        session=session,
    )
    assert zero_res.inserts == []
    assert zero_res.output_path.is_file()
    zero_tl = Timeline.model_validate_json(zero_res.timeline_path.read_text())
    assert len(zero_tl.assets) == 2


@needs_ffmpeg
def test_automatic_frequency_slider_with_layout_cycle_and_procedural_fallback(tmp_path: Path) -> None:
    storage_root = tmp_path / "storage"
    session = _make_session()
    tenant = Tenant(id=uuid.uuid4(), name="Auto Slider Tenant")
    session.add(tenant)
    session.commit()

    base_upload = _register_ready_upload(
        session, storage_root, tenant.id, hex_color="0x121c40", duration_s=11.0, with_audio=True
    )
    job = Job(id=uuid.uuid4(), tenant_id=tenant.id, topic="Auto B-roll", source_upload_id=base_upload.id)
    session.add(job)
    session.commit()

    words = _words(
        "welcome everyone today our dashboard tracks enterprise retention and automated logistics "
        "across global warehouses while forecasting quarterly revenue milestones accurately",
        step_ms=430,
        start_ms=150,
    )
    res = render_uploaded_footage_with_broll(
        storage_root=storage_root,
        tenant_id=tenant.id,
        job_id=job.id,
        upload_id=base_upload.id,
        words=words,
        frequency=70,
        layout_cycle=("cover", "split_50_50", "pip"),
        slot_ms=1800,
        session=session,
    )
    assert len(res.inserts) >= 2
    assert {ins.provenance.source for ins in res.inserts} == {"procedural-broll"}
    assert [ins.layout for ins in res.inserts[:2]] == ["full", "split-50"]
    tl = Timeline.model_validate_json(res.timeline_path.read_text())
    assert len(tl.assets) == 2 + len(res.inserts)
    assert abs(res.verification["fps"] - 30.0) <= 0.5


@needs_ffmpeg
def test_tenant_isolation_404_and_symlink_confinement_and_env_scrub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage_root = tmp_path / "storage"
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir(parents=True, exist_ok=True)
    secret_mp4 = _synth_video(outside_dir / "secret.mp4", hex_color="0xff0000", duration_s=1.5)

    session = _make_session()
    tenant_a = Tenant(id=uuid.uuid4(), name="Tenant A")
    tenant_b = Tenant(id=uuid.uuid4(), name="Tenant B")
    session.add_all([tenant_a, tenant_b])
    session.commit()

    upload_a = _register_ready_upload(session, storage_root, tenant_a.id, hex_color="0x121c40", duration_s=2.5)
    upload_b = _register_ready_upload(session, storage_root, tenant_b.id, hex_color="0x223344", duration_s=2.5)
    deleted_upload_a = _register_ready_upload(
        session, storage_root, tenant_a.id, hex_color="0x121c40", duration_s=2.0, deleted=True
    )
    pending_upload_a = _register_ready_upload(
        session,
        storage_root,
        tenant_a.id,
        hex_color="0x121c40",
        duration_s=2.0,
        status=UploadStatus.PENDING,
    )

    job_a = Job(id=uuid.uuid4(), tenant_id=tenant_a.id, topic="Job A", source_upload_id=upload_a.id)
    job_b = Job(id=uuid.uuid4(), tenant_id=tenant_b.id, topic="Job B", source_upload_id=upload_b.id)
    session.add_all([job_a, job_b])
    session.commit()

    def _assert_404(fn, *args, **kwargs) -> None:
        with pytest.raises(BrollResourceNotFoundError) as exc:
            fn(*args, **kwargs)
        assert exc.value.status_code == 404

    # Cross-tenant job_id, cross-tenant base upload_id, missing IDs, deleted/pending uploads, traversal IDs
    _assert_404(resolve_tenant_broll_job, storage_root, tenant_a.id, job_b.id, upload_a.id, session=session)
    _assert_404(resolve_tenant_broll_job, storage_root, tenant_a.id, job_a.id, upload_b.id, session=session)
    _assert_404(resolve_tenant_broll_job, storage_root, tenant_a.id, uuid.uuid4(), upload_a.id, session=session)
    _assert_404(resolve_tenant_broll_job, storage_root, tenant_a.id, job_a.id, uuid.uuid4(), session=session)
    _assert_404(resolve_tenant_broll_job, storage_root, tenant_a.id, job_a.id, deleted_upload_a.id, session=session)
    _assert_404(resolve_tenant_broll_job, storage_root, tenant_a.id, job_a.id, pending_upload_a.id, session=session)
    for bad_id in ("../escape", "nested/id", "bad\x00id", "not-a-uuid"):
        _assert_404(resolve_tenant_broll_job, storage_root, tenant_a.id, bad_id, upload_a.id, session=session)
        _assert_404(resolve_tenant_broll_job, storage_root, tenant_a.id, job_a.id, bad_id, session=session)

    # Cross-tenant B-roll asset_upload_id & deleted B-roll asset_upload_id -> 404
    ctx_a = resolve_tenant_broll_job(storage_root, tenant_a.id, job_a.id, upload_a.id, session=session)
    for forbidden_uid in (upload_b.id, deleted_upload_a.id, pending_upload_a.id, uuid.uuid4(), "../escape"):
        _assert_404(
            resolve_broll_assets,
            ctx_a,
            [
                plan_broll_inserts(
                    words=[],
                    total_ms=2500,
                    frequency=0,
                    manual_inserts=[
                        BrollInsertSpec(
                            start_ms=500,
                            end_ms=1500,
                            query="chart",
                            layout="cover",
                            asset_upload_id=forbidden_uid,
                        )
                    ],
                )[0]
            ],
            storage_root=storage_root,
            session=session,
        )

    # Symlinked clip inside tenants/<tenant>/assets/ -> 404
    lib_a = asset_library.library_dir(storage_root, tenant_a.id)
    lib_a.mkdir(parents=True, exist_ok=True)
    sym_clip = lib_a / "leaked-chart.mp4"
    sym_clip.symlink_to(secret_mp4)
    planned_lib = plan_broll_inserts(
        words=[],
        total_ms=2500,
        frequency=0,
        manual_inserts=[BrollInsertSpec(start_ms=500, end_ms=1500, query="chart", layout="cover")],
    )
    _assert_404(resolve_broll_assets, ctx_a, planned_lib, storage_root=storage_root, session=session)
    sym_clip.unlink()

    # Symlinked .json sidecar inside tenants/<tenant>/assets/ -> 404
    valid_clip = lib_a / "safe-chart.mp4"
    shutil.copyfile(secret_mp4, valid_clip)
    outside_json = outside_dir / "meta.json"
    outside_json.write_text('{"tags":["chart"]}')
    sym_sidecar = lib_a / "safe-chart.json"
    sym_sidecar.symlink_to(outside_json)
    _assert_404(resolve_broll_assets, ctx_a, planned_lib, storage_root=storage_root, session=session)
    sym_sidecar.unlink()

    # Symlinked job directory -> 404
    job_sym = Job(id=uuid.uuid4(), tenant_id=tenant_a.id, topic="Symlink job", source_upload_id=upload_a.id)
    session.add(job_sym)
    session.commit()
    job_sym_path = storage_root / "tenants" / str(tenant_a.id) / "jobs" / str(job_sym.id)
    job_sym_path.parent.mkdir(parents=True, exist_ok=True)
    job_sym_path.symlink_to(outside_dir)
    _assert_404(resolve_tenant_broll_job, storage_root, tenant_a.id, job_sym.id, upload_a.id, session=session)
    job_sym_path.unlink()

    # Symlinked upload source -> 404
    sym_upload_id = uuid.uuid4()
    sym_upload_src = ingest.source_path(storage_root, tenant_a.id, sym_upload_id)
    sym_upload_src.parent.mkdir(parents=True, exist_ok=True)
    sym_upload_src.symlink_to(secret_mp4)
    sym_upload_row = Upload(
        id=sym_upload_id,
        tenant_id=tenant_a.id,
        filename="sym.mp4",
        content_type="video/mp4",
        size_bytes=secret_mp4.stat().st_size,
        received_bytes=secret_mp4.stat().st_size,
        status=UploadStatus.READY,
        container="mov",
        duration_ms=1500,
        width=1080,
        height=1920,
        has_audio=True,
        sha256="a" * 64,
        completed_at=utcnow(),
    )
    job_sym_up = Job(id=uuid.uuid4(), tenant_id=tenant_a.id, topic="Sym up", source_upload_id=sym_upload_id)
    session.add_all([sym_upload_row, job_sym_up])
    session.commit()
    _assert_404(resolve_tenant_broll_job, storage_root, tenant_a.id, job_sym_up.id, sym_upload_id, session=session)
    sym_upload_src.unlink()

    # Subprocess environment scrub check
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-do-not-leak")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret")
    monkeypatch.setenv("DATABASE_URL", "postgresql://secret")
    env = _scrubbed_env()
    assert "OPENAI_API_KEY" not in env
    assert "ANTHROPIC_API_KEY" not in env
    assert "DATABASE_URL" not in env
    assert set(env).issubset({"PATH", "TMPDIR", "LANG", "LC_ALL", "HOME"})
    assert os.environ.get("OPENAI_API_KEY") == "sk-secret-do-not-leak"
