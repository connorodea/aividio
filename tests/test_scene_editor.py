from __future__ import annotations

import hashlib
import importlib
import json
import math
import os
import shutil
import struct
import uuid
import wave
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from video_studio import ingest
from video_studio import render as render_mod
from video_studio.db import Batch, ChannelProfile, Job, JobStatus, Tenant, Upload, UploadStatus, utcnow
from video_studio.proc import run_bounded
from video_studio.providers.offline import ProceduralMediaProvider
from video_studio.timeline import (
    Asset,
    AudioClip,
    Caption,
    CaptionWord,
    Card,
    CutFx,
    Provenance,
    Timeline,
    VisualClip,
)


def _se() -> Any:
    return importlib.import_module("video_studio.scene_editor")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_solid_png(path: Path, rgb: tuple[int, int, int], *, width: int = 1080, height: int = 1920) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (width, height), rgb)
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle(
        [120, height // 2 - 180, width - 120, height // 2 + 180],
        radius=36,
        outline=(255, 255, 255),
        width=8,
    )
    img.save(path, format="PNG")
    return _sha256_file(path)


def _write_tone_wav(path: Path, *, freq_hz: float, duration_ms: int, sr: int = 44100) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_samples = int(round(duration_ms * sr / 1000.0))
    pcm = bytearray(n_samples * 2)
    for i in range(n_samples):
        t = i / sr
        sample = int(round(0.26 * math.sin(2.0 * math.pi * freq_hz * t) * 32767.0))
        struct.pack_into("<h", pcm, i * 2, sample)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(pcm))
    return _sha256_file(path)


def _write_short_mp4(path: Path, rgb_hex: str, *, duration_s: float = 2.5, fps: int = 30) -> str:
    ffmpeg_exe = shutil.which("ffmpeg")
    assert ffmpeg_exe is not None
    path.parent.mkdir(parents=True, exist_ok=True)
    res = run_bounded(
        [
            ffmpeg_exe,
            "-nostdin",
            "-hide_banner",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c=0x{rgb_hex}:s=1080x1920:r={fps}:d={duration_s:.3f}",
            "-threads",
            "2",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-f",
            "mp4",
            str(path),
        ],
        timeout=60,
    )
    assert res.returncode == 0, res.stderr.decode(errors="replace")
    return _sha256_file(path)


def _build_parent_three_scene_job(
    job_dir: Path,
    *,
    durations_ms: tuple[int, int, int] = (2000, 2000, 2000),
    include_bed_audio: bool = False,
) -> Timeline:
    d0, d1, d2 = durations_ms
    total_ms = d0 + d1 + d2
    s0, s1, s2 = 0, d0, d0 + d1

    colors = [
        ("vis_red", "assets/scene_red.png", (220, 38, 38), "aud_red", "assets/aud_red.wav", 220.0, "Alpha scene"),
        ("vis_cyan", "assets/scene_cyan.png", (6, 182, 212), "aud_cyan", "assets/aud_cyan.wav", 330.0, "Bravo scene"),
        (
            "vis_amber",
            "assets/scene_amber.png",
            (245, 158, 11),
            "aud_amber",
            "assets/aud_amber.wav",
            440.0,
            "Charlie scene",
        ),
    ]
    starts = [s0, s1, s2]
    durs = [d0, d1, d2]

    assets: list[Asset] = []
    items: list[Any] = []
    for idx, (vid_id, vid_rel, rgb, aud_id, aud_rel, freq, label) in enumerate(colors):
        v_sha = _write_solid_png(job_dir / vid_rel, rgb)
        a_sha = _write_tone_wav(job_dir / aud_rel, freq_hz=freq, duration_ms=durs[idx])
        assets.append(
            Asset(
                id=vid_id,
                kind="image",
                path=vid_rel,
                sha256=v_sha,
                provenance=Provenance(source="stock", license="internal-test"),
            )
        )
        assets.append(
            Asset(
                id=aud_id,
                kind="audio",
                path=aud_rel,
                sha256=a_sha,
                provenance=Provenance(source="tts", license="generated", engine="kokoro", voice="af_heart"),
            )
        )
        st = starts[idx]
        du = durs[idx]
        items.append(VisualClip(asset_id=vid_id, start_ms=st, duration_ms=du, motion="zoom_in"))
        items.append(AudioClip(asset_id=aud_id, start_ms=st, duration_ms=du - 80, gain_db=0.0))
        w1, w2 = label.split()
        items.append(
            Caption(
                text=label,
                start_ms=st + 100,
                duration_ms=du - 250,
                words=[
                    CaptionWord(text=w1, start_ms=st + 100, end_ms=st + du // 2),
                    CaptionWord(text=w2, start_ms=st + du // 2, end_ms=st + du - 150),
                ],
            )
        )
        items.append(
            Card(
                role="text",
                heading=f"Tag {idx}",
                lines=[label],
                start_ms=st + 120,
                duration_ms=min(800, du - 240),
            )
        )

    if include_bed_audio:
        bed_rel = "assets/bed_full.wav"
        bed_sha = _write_tone_wav(job_dir / bed_rel, freq_hz=110.0, duration_ms=total_ms)
        assets.append(
            Asset(
                id="aud_bed",
                kind="audio",
                path=bed_rel,
                sha256=bed_sha,
                provenance=Provenance(source="music", license="internal-test"),
            )
        )
        items.append(AudioClip(asset_id="aud_bed", start_ms=0, duration_ms=total_ms, gain_db=-16.0))
        items.append(
            Card(
                role="disclaimer",
                heading="Notice",
                lines=["Informational content"],
                start_ms=0,
                duration_ms=total_ms,
            )
        )

    tl = Timeline(
        width=1080,
        height=1920,
        fps=30,
        duration_ms=total_ms,
        assets=assets,
        items=items,
        cuts=[
            CutFx(at_ms=s1, name="fade", duration_ms=300),
            CutFx(at_ms=s2, name="wipeleft", duration_ms=300),
        ],
    )
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / "timeline.json").write_text(tl.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return tl


def _make_sqlite_session() -> Session:
    engine = create_engine("sqlite:///:memory:")
    for tbl in (Tenant.__table__, Batch.__table__, Upload.__table__, Job.__table__, ChannelProfile.__table__):
        tbl.create(engine)
    return Session(engine)


def test_pure_reorder_shifts_captions_words_audio_cards_cuts_and_validates(tmp_path: Path) -> None:
    se = _se()
    parent_dir = tmp_path / "parent_uneven"
    tl = _build_parent_three_scene_job(parent_dir, durations_ms=(1500, 2500, 2000), include_bed_audio=True)
    before_json = tl.model_dump_json()

    # Invalid reorder permutations raise ValueError
    for bad_order in ([], [0, 1], [0, 0, 1], [0, 1, 5], [-1, 0, 1]):
        with pytest.raises(ValueError):
            req_bad = se.SceneEditRequest(ops=[se.ReorderScenesOp(order=bad_order)])
            se.apply_scene_edits(tl, req_bad)

    # Reorder [2, 0, 1]: new scene durations [2000, 1500, 2500] -> starts [0, 2000, 3500]
    req = se.SceneEditRequest(ops=[se.ReorderScenesOp(order=[2, 0, 1])])
    edited = se.apply_scene_edits(tl, req)

    # Input timeline was never mutated
    assert tl.model_dump_json() == before_json
    assert edited.duration_ms == 6000

    vis = edited.visuals()
    assert [(v.asset_id, v.start_ms, v.duration_ms) for v in vis] == [
        ("vis_amber", 0, 2000),
        ("vis_red", 2000, 1500),
        ("vis_cyan", 3500, 2500),
    ]

    caps = edited.captions()
    assert [(c.text, c.start_ms, c.duration_ms) for c in caps] == [
        ("Charlie scene", 100, 1750),
        ("Alpha scene", 2100, 1250),
        ("Bravo scene", 3600, 2250),
    ]
    assert caps[0].words is not None
    assert [(w.text, w.start_ms, w.end_ms) for w in caps[0].words] == [
        ("Charlie", 100, 1000),
        ("scene", 1000, 1850),
    ]
    assert caps[1].words is not None
    assert [(w.text, w.start_ms, w.end_ms) for w in caps[1].words] == [
        ("Alpha", 2100, 2750),
        ("scene", 2750, 3350),
    ]
    assert caps[2].words is not None
    assert [(w.text, w.start_ms, w.end_ms) for w in caps[2].words] == [
        ("Bravo", 3600, 4750),
        ("scene", 4750, 5850),
    ]

    aud_by_id = {a.asset_id: (a.start_ms, a.duration_ms) for a in edited.audio()}
    assert aud_by_id == {
        "aud_amber": (0, 1920),
        "aud_red": (2000, 1420),
        "aud_cyan": (3500, 2420),
        "aud_bed": (0, 6000),
    }

    cards_by_heading = {c.heading: (c.start_ms, c.duration_ms) for c in edited.cards()}
    assert cards_by_heading == {
        "Tag 2": (120, 800),
        "Tag 0": (2120, 800),
        "Tag 1": (3620, 800),
        "Notice": (0, 6000),
    }

    assert [(c.at_ms, c.name) for c in edited.cuts] == [
        (2000, "fade"),
        (3500, "wipeleft"),
    ]


def test_summarize_scenes_and_media_provider_adapter(tmp_path: Path) -> None:
    se = _se()
    parent_dir = tmp_path / "parent_summary"
    tl = _build_parent_three_scene_job(parent_dir, durations_ms=(1500, 2500, 2000))

    summary = se.summarize_scenes(tl)
    assert len(summary) == 3
    assert [s["index"] for s in summary] == [0, 1, 2]
    assert [s["asset_id"] for s in summary] == ["vis_red", "vis_cyan", "vis_amber"]
    assert [s["captions"] for s in summary] == [["Alpha scene"], ["Bravo scene"], ["Charlie scene"]]

    adapter = se.MediaProviderSceneGenerator(ProceduralMediaProvider())
    out_dir = tmp_path / "adapted" / "assets"
    asset = adapter.generate_scene_visual(
        "Stormy ocean waves",
        scene_index=1,
        width=1080,
        height=1920,
        duration_ms=2500,
        out_dir=out_dir,
    )
    assert asset.kind == "image"
    assert asset.path.startswith("assets/")
    assert (tmp_path / "adapted" / asset.path).is_file()
    assert _sha256_file(tmp_path / "adapted" / asset.path) == asset.sha256


def test_pure_replace_and_regenerate_only_touch_target_scene(tmp_path: Path) -> None:
    se = _se()
    parent_dir = tmp_path / "parent_ops"
    tl = _build_parent_three_scene_job(parent_dir)

    bad_audio_asset = Asset(
        id="bad_aud",
        kind="audio",
        path="assets/aud_red.wav",
        sha256="a" * 64,
        provenance=Provenance(source="upload", license="tenant-upload"),
    )
    with pytest.raises(ValueError):
        se.ReplaceSceneMediaOp(scene_index=0, asset=bad_audio_asset)

    vid_rel = "assets/repl_clip.mp4"
    vid_sha = _write_short_mp4(parent_dir / vid_rel, "8B5CF6", duration_s=2.2)
    vid_asset = Asset(
        id="vis_upload_mp4",
        kind="video",
        path=vid_rel,
        sha256=vid_sha,
        provenance=Provenance(source="upload", license="tenant-upload", upload_id="up-123"),
    )
    with pytest.raises(ValueError):
        se.apply_scene_edits(tl, se.SceneEditRequest(ops=[se.ReplaceSceneMediaOp(scene_index=9, asset=vid_asset)]))

    calls: list[tuple[int, str]] = []
    proc_gen = se.ProceduralSceneMediaGenerator()

    class _SpyGenerator:
        def generate_scene_visual(
            self,
            prompt: str,
            *,
            scene_index: int,
            width: int,
            height: int,
            duration_ms: int,
            out_dir: Path,
        ) -> Asset:
            calls.append((scene_index, prompt))
            return proc_gen.generate_scene_visual(
                prompt,
                scene_index=scene_index,
                width=width,
                height=height,
                duration_ms=duration_ms,
                out_dir=out_dir,
            )

    gen_dir = tmp_path / "gen_out" / "assets"
    edited = se.apply_scene_edits(
        tl,
        se.SceneEditRequest(
            ops=[
                se.ReplaceSceneMediaOp(scene_index=0, asset=vid_asset),
                se.RegenerateSceneMediaOp(scene_index=2, prompt="Neon indigo geometric skyline", motion="zoom_out"),
            ]
        ),
        generator=_SpyGenerator(),
        generated_assets_dir=gen_dir,
    )

    assert calls == [(2, "Neon indigo geometric skyline")]
    vis = edited.visuals()
    assert vis[0].asset_id == "vis_upload_mp4"
    assert vis[0].motion == "none"
    assert vis[1].asset_id == "vis_cyan"
    assert vis[1].motion == "zoom_in"
    assert vis[2].asset_id != "vis_amber"
    assert vis[2].motion == "zoom_out"

    asset_ids = {a.id for a in edited.assets}
    assert "vis_red" not in asset_ids
    assert "vis_amber" not in asset_ids
    assert {"vis_upload_mp4", "vis_cyan", vis[2].asset_id, "aud_red", "aud_cyan", "aud_amber"} == asset_ids

    regen_asset = edited.asset(vis[2].asset_id)
    regen_file = tmp_path / "gen_out" / regen_asset.path
    assert regen_file.is_file()
    assert _sha256_file(regen_file) == regen_asset.sha256


def test_child_job_hardlink_asset_reuse_render_and_multi_gen_tamper_evident_lineage(tmp_path: Path) -> None:
    se = _se()
    db = _make_sqlite_session()
    tenant = Tenant(id=uuid.uuid4(), name="Studio Alpha", plan="pro", created_at=utcnow())
    db.add(tenant)

    storage_root = tmp_path / "storage"
    v1_id = uuid.uuid4()
    v1_dir = storage_root / "jobs" / str(v1_id)
    v1_tl = _build_parent_three_scene_job(v1_dir, durations_ms=(2000, 2000, 2000))

    v1_job = Job(
        id=v1_id,
        tenant_id=tenant.id,
        topic="Three-scene architecture showcase",
        template="bold",
        status=JobStatus.SUCCEEDED,
        created_at=utcnow(),
    )
    db.add(v1_job)

    with pytest.MonkeyPatch.context():
        work_v1 = tmp_path / "work_v1"
        render_mod.render(v1_tl, v1_dir, work_v1, v1_dir / "output.mp4", timeout_s=120)
        v1_verify = render_mod.verify_output(v1_dir / "output.mp4", v1_tl, tolerance_ms=150)
        (v1_dir / "verify.json").write_text(json.dumps(v1_verify, indent=2) + "\n", encoding="utf-8")

    upload_id = uuid.uuid4()
    up_src = ingest.source_path(storage_root, tenant.id, upload_id)
    up_sha = _write_solid_png(up_src, (139, 92, 246))
    upload_row = Upload(
        id=upload_id,
        tenant_id=tenant.id,
        filename="violet_slide.png",
        content_type="image/png",
        size_bytes=up_src.stat().st_size,
        received_bytes=up_src.stat().st_size,
        status=UploadStatus.READY,
        sha256=up_sha,
        width=1080,
        height=1920,
        created_at=utcnow(),
        completed_at=utcnow(),
    )
    db.add(upload_row)
    db.commit()

    gen_calls: list[int] = []
    base_gen = se.ProceduralSceneMediaGenerator()

    class _CountingGen:
        def generate_scene_visual(
            self,
            prompt: str,
            *,
            scene_index: int,
            width: int,
            height: int,
            duration_ms: int,
            out_dir: Path,
        ) -> Asset:
            gen_calls.append(scene_index)
            return base_gen.generate_scene_visual(
                prompt,
                scene_index=scene_index,
                width=width,
                height=height,
                duration_ms=duration_ms,
                out_dir=out_dir,
            )

    v2_id = uuid.uuid4()
    v2_dir = storage_root / "jobs" / str(v2_id)
    req_v2 = se.SceneEditRequest(
        ops=[
            se.ReorderScenesOp(order=[2, 0, 1]),
            se.ReplaceSceneMediaOp(scene_index=1, upload_id=str(upload_id), motion="zoom_out"),
            se.RegenerateSceneMediaOp(scene_index=2, prompt="Emerald studio horizon grid", motion="zoom_in"),
        ]
    )
    res_v2 = se.create_child_scene_edit_job(
        parent_job_dir=v1_dir,
        child_job_dir=v2_dir,
        storage_root=storage_root,
        request=req_v2,
        parent_job_id=v1_id,
        child_job_id=v2_id,
        db=db,
        tenant_id=tenant.id,
        generator=_CountingGen(),
        render_output=True,
    )

    assert gen_calls == [2]
    assert set(res_v2.reused_asset_ids) == {"vis_amber", "aud_red", "aud_cyan", "aud_amber"}
    assert len(res_v2.created_asset_ids) == 2

    for reused_id in res_v2.reused_asset_ids:
        rel_p = res_v2.timeline.asset(reused_id).path
        p_stat = os.stat(v1_dir / rel_p)
        c_stat = os.stat(v2_dir / rel_p)
        assert p_stat.st_ino == c_stat.st_ino
        assert _sha256_file(v1_dir / rel_p) == _sha256_file(v2_dir / rel_p)

    slot1_asset = res_v2.timeline.asset(res_v2.timeline.visuals()[1].asset_id)
    assert slot1_asset.provenance.source == "upload"
    assert slot1_asset.provenance.upload_id == str(upload_id)

    assert res_v2.output_mp4 is not None and res_v2.output_mp4.is_file()
    v2_verify_disk = json.loads((v2_dir / "verify.json").read_text(encoding="utf-8"))
    assert v2_verify_disk["width"] == 1080
    assert v2_verify_disk["height"] == 1920
    assert v2_verify_disk["video_codec"] == "h264"
    assert v2_verify_disk["audio_codec"] == "aac"
    assert abs(v2_verify_disk["duration_ms"] - 6000) <= 150
    assert v2_verify_disk["scene_edit"]["version_number"] == 2
    assert v2_verify_disk["scene_edit"]["parent_job_id"] == str(v1_id)
    assert v2_verify_disk["scene_edit"]["root_job_id"] == str(v1_id)

    v3_id = uuid.uuid4()
    v3_dir = storage_root / "jobs" / str(v3_id)
    res_v3 = se.create_child_scene_edit_job(
        parent_job_dir=v2_dir,
        child_job_dir=v3_dir,
        storage_root=storage_root,
        request=se.SceneEditRequest(ops=[se.ReorderScenesOp(order=[1, 0, 2])]),
        parent_job_id=v2_id,
        child_job_id=v3_id,
        db=db,
        tenant_id=tenant.id,
        render_output=False,
    )
    assert res_v3.version_entry.version_number == 3
    assert res_v3.version_entry.parent_job_id == str(v2_id)
    assert res_v3.version_entry.root_job_id == str(v1_id)

    for q_dir in (v1_dir, v2_dir, v3_dir):
        versions = se.list_scene_edit_versions(q_dir, storage_root=storage_root)
        assert [v.version_number for v in versions] == [1, 2, 3]
        assert [v.job_id for v in versions] == [str(v1_id), str(v2_id), str(v3_id)]
        assert versions[0].prev_entry_hash == "GENESIS"
        assert versions[1].prev_entry_hash == versions[0].entry_hash
        assert versions[2].prev_entry_hash == versions[1].entry_hash

    v3_tl_path = v3_dir / "timeline.json"
    orig_v3_bytes = v3_tl_path.read_bytes()
    v3_tl_path.write_bytes(orig_v3_bytes + b"\n")
    with pytest.raises(se.SceneVersionTamperError):
        se.list_scene_edit_versions(v3_dir, storage_root=storage_root)
    v3_tl_path.write_bytes(orig_v3_bytes)

    amber_path = v1_dir / "assets/scene_amber.png"
    orig_amber = amber_path.read_bytes()
    amber_path.write_bytes(b"corrupted-bytes")
    with pytest.raises(se.SceneEditorError):
        se.create_child_scene_edit_job(
            parent_job_dir=v1_dir,
            child_job_dir=storage_root / "jobs" / str(uuid.uuid4()),
            storage_root=storage_root,
            request=se.SceneEditRequest(ops=[se.ReorderScenesOp(order=[1, 0, 2])]),
            parent_job_id=v1_id,
            child_job_id=uuid.uuid4(),
            render_output=False,
        )
    amber_path.write_bytes(orig_amber)


def test_tenant_404_isolation_and_symlink_traversal_confinement(tmp_path: Path) -> None:
    se = _se()
    assert issubclass(se.SceneEditorNotFoundError, LookupError)

    db = _make_sqlite_session()
    tenant_a = Tenant(id=uuid.uuid4(), name="Tenant A", plan="pro", created_at=utcnow())
    tenant_b = Tenant(id=uuid.uuid4(), name="Tenant B", plan="pro", created_at=utcnow())
    db.add_all([tenant_a, tenant_b])

    storage_root = tmp_path / "storage"
    job_a_id = uuid.uuid4()
    job_a_dir = storage_root / "jobs" / str(job_a_id)
    _build_parent_three_scene_job(job_a_dir)
    job_a = Job(
        id=job_a_id,
        tenant_id=tenant_a.id,
        topic="Tenant A job",
        template="bold",
        status=JobStatus.SUCCEEDED,
        created_at=utcnow(),
    )

    up_b_id = uuid.uuid4()
    up_b_src = ingest.source_path(storage_root, tenant_b.id, up_b_id)
    up_b_sha = _write_solid_png(up_b_src, (20, 184, 166))
    up_b = Upload(
        id=up_b_id,
        tenant_id=tenant_b.id,
        filename="b_asset.png",
        content_type="image/png",
        size_bytes=up_b_src.stat().st_size,
        received_bytes=up_b_src.stat().st_size,
        status=UploadStatus.READY,
        sha256=up_b_sha,
        created_at=utcnow(),
    )

    up_del_id = uuid.uuid4()
    up_del_src = ingest.source_path(storage_root, tenant_a.id, up_del_id)
    up_del_sha = _write_solid_png(up_del_src, (244, 63, 94))
    up_del = Upload(
        id=up_del_id,
        tenant_id=tenant_a.id,
        filename="deleted_asset.png",
        content_type="image/png",
        size_bytes=up_del_src.stat().st_size,
        received_bytes=up_del_src.stat().st_size,
        status=UploadStatus.DELETED,
        sha256=up_del_sha,
        created_at=utcnow(),
        deleted_at=utcnow(),
    )
    db.add_all([job_a, up_b, up_del])
    db.commit()

    resolved_job, resolved_dir = se.resolve_tenant_scene_job(
        db,
        tenant_id=tenant_a.id,
        job_id=job_a_id,
        storage_root=storage_root,
    )
    assert resolved_job.id == job_a_id
    assert resolved_dir == job_a_dir.resolve()

    for bad_job in (job_a_id, uuid.uuid4(), "../escape", "nested/id", "bad\x00id"):
        caller_tenant = tenant_b.id if bad_job == job_a_id else tenant_a.id
        with pytest.raises(se.SceneEditorNotFoundError) as exc_info:
            se.resolve_tenant_scene_job(
                db,
                tenant_id=caller_tenant,
                job_id=bad_job,
                storage_root=storage_root,
            )
        assert exc_info.value.status_code == 404

    for bad_up in (str(up_b_id), str(up_del_id), str(uuid.uuid4()), "../outside"):
        with pytest.raises(se.SceneEditorNotFoundError) as exc_info:
            se.create_child_scene_edit_job(
                parent_job_dir=job_a_dir,
                child_job_dir=storage_root / "jobs" / str(uuid.uuid4()),
                storage_root=storage_root,
                request=se.SceneEditRequest(ops=[se.ReplaceSceneMediaOp(scene_index=0, upload_id=bad_up)]),
                parent_job_id=job_a_id,
                child_job_id=uuid.uuid4(),
                db=db,
                tenant_id=tenant_a.id,
                render_output=False,
            )
        assert exc_info.value.status_code == 404

    outside_dir = tmp_path / "outside_secret"
    outside_dir.mkdir()
    sym_job_id = uuid.uuid4()
    sym_job = Job(
        id=sym_job_id,
        tenant_id=tenant_a.id,
        topic="Symlink job",
        template="bold",
        status=JobStatus.SUCCEEDED,
        created_at=utcnow(),
    )
    db.add(sym_job)
    db.commit()
    (storage_root / "jobs" / str(sym_job_id)).symlink_to(outside_dir, target_is_directory=True)

    with pytest.raises(se.SceneEditorNotFoundError) as sym_exc:
        se.resolve_tenant_scene_job(
            db,
            tenant_id=tenant_a.id,
            job_id=sym_job_id,
            storage_root=storage_root,
        )
    assert sym_exc.value.status_code == 404
