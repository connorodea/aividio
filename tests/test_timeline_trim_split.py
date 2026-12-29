"""Tests for timeline trim, split, and scene-duration child-job engine (roadmap task 08-005)."""

from __future__ import annotations

import hashlib
import math
import os
import struct
import subprocess
import wave
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from video_studio import edits, render
from video_studio.timeline import (
    Asset,
    AudioClip,
    Caption,
    CaptionWord,
    Card,
    CutFx,
    EffectAsset,
    Effects,
    Provenance,
    SfxFx,
    Timeline,
    TransitionFx,
    VisualClip,
)
from video_studio.timeline_trim_split import (
    MIN_CLIP_MS,
    KeyboardCommand,
    SetSceneDurationOp,
    SplitClipOp,
    TimelineChildJobStore,
    TimelineEditorError,
    TimelineEditorSession,
    TimelineJobNotFoundError,
    TrimClipOp,
    apply_timeline_ops,
    materialize_edited_assets,
    snap_to_frame_ms,
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_tone_wav(path: Path, *, duration_ms: int, freq_hz: float, sample_rate: int = 24000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_samples = max(1, int(sample_rate * duration_ms / 1000))
    buf = bytearray(n_samples * 2)
    for idx in range(n_samples):
        t = idx / sample_rate
        amp = 0.35 * math.sin(2.0 * math.pi * freq_hz * t)
        val = max(-32767, min(32767, int(amp * 32767)))
        struct.pack_into("<h", buf, idx * 2, val)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(buf))


def _write_color_mp4(
    path: Path,
    *,
    color_rgb: tuple[int, int, int],
    label: str,
    duration_ms: int,
    width: int = 1080,
    height: int = 1920,
    fps: int = 30,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    still = path.with_suffix(".still.png")
    img = Image.new("RGB", (width, height), color_rgb)
    draw = ImageDraw.Draw(img)
    draw.rectangle([80, 180, width - 80, 340], fill=(15, 23, 42))
    draw.text((130, 235), label, fill=(255, 255, 255))
    img.save(still, format="PNG")
    try:
        subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-loop",
                "1",
                "-framerate",
                str(fps),
                "-i",
                str(still),
                "-t",
                f"{duration_ms / 1000:.3f}",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                "-r",
                str(fps),
                str(path),
            ],
            check=True,
            timeout=60,
        )
    finally:
        still.unlink(missing_ok=True)


def _build_three_scene_fixture(asset_root: Path) -> Timeline:
    """Create a 3-scene 9000ms 1080x1920@30fps timeline with distinct video + WAV assets."""
    asset_root.mkdir(parents=True, exist_ok=True)
    specs = [
        ("scene0", (28, 78, 216), "SCENE 0 BLUE", 330.0),
        ("scene1", (16, 185, 129), "SCENE 1 EMERALD", 440.0),
        ("scene2", (217, 119, 6), "SCENE 2 AMBER", 554.37),
    ]
    assets: list[Asset] = []
    items: list[VisualClip | AudioClip | Caption | Card] = []

    for idx, (slug, rgb, label, freq) in enumerate(specs):
        vid_rel = f"{slug}.mp4"
        aud_rel = f"{slug}.wav"
        vid_path = asset_root / vid_rel
        aud_path = asset_root / aud_rel
        _write_color_mp4(vid_path, color_rgb=rgb, label=label, duration_ms=3000)
        _write_tone_wav(aud_path, duration_ms=3000, freq_hz=freq)

        assets.append(
            Asset(
                id=f"vid_{idx}",
                kind="video",
                path=vid_rel,
                sha256=_sha256(vid_path),
                provenance=Provenance(source="procedural", license="CC0-1.0", author="video-studio"),
            )
        )
        assets.append(
            Asset(
                id=f"aud_{idx}",
                kind="audio",
                path=aud_rel,
                sha256=_sha256(aud_path),
                provenance=Provenance(
                    source="tts",
                    license="CC0-1.0",
                    engine="procedural_tone",
                    voice="am_michael",
                    speed=1.0,
                ),
            )
        )
        start_ms = idx * 3000
        items.append(
            VisualClip(
                asset_id=f"vid_{idx}",
                start_ms=start_ms,
                duration_ms=3000,
                motion="none",
            )
        )
        items.append(
            AudioClip(
                asset_id=f"aud_{idx}",
                start_ms=start_ms,
                duration_ms=3000,
                gain_db=-3.0,
            )
        )

    # Captions with word-level timings in each scene (Scene 1 caption straddles 4500ms midpoint)
    items.extend(
        [
            Caption(
                text="Opening hook starts strong",
                start_ms=200,
                duration_ms=2400,
                words=[
                    CaptionWord(text="Opening", start_ms=200, end_ms=800),
                    CaptionWord(text="hook", start_ms=800, end_ms=1400),
                    CaptionWord(text="starts", start_ms=1400, end_ms=2000),
                    CaptionWord(text="strong", start_ms=2000, end_ms=2600),
                ],
            ),
            Caption(
                text="Middle scene splits cleanly here",
                start_ms=3300,
                duration_ms=2400,
                words=[
                    CaptionWord(text="Middle", start_ms=3300, end_ms=3800),
                    CaptionWord(text="scene", start_ms=3800, end_ms=4300),
                    CaptionWord(text="splits", start_ms=4300, end_ms=4700),
                    CaptionWord(text="cleanly", start_ms=4700, end_ms=5200),
                    CaptionWord(text="here", start_ms=5200, end_ms=5700),
                ],
            ),
            Caption(
                text="Closing call to action",
                start_ms=6300,
                duration_ms=2200,
                words=[
                    CaptionWord(text="Closing", start_ms=6300, end_ms=6850),
                    CaptionWord(text="call", start_ms=6850, end_ms=7350),
                    CaptionWord(text="to", start_ms=7350, end_ms=7800),
                    CaptionWord(text="action", start_ms=7800, end_ms=8500),
                ],
            ),
            Card(
                role="text",
                heading="KEY TAKEAWAY",
                lines=["Frame-accurate edits"],
                start_ms=6400,
                duration_ms=2000,
            ),
        ]
    )

    return Timeline(
        width=1080,
        height=1920,
        fps=30,
        duration_ms=9000,
        assets=assets,
        items=items,
        cuts=[
            CutFx(at_ms=3000, name="fade", duration_ms=300),
            CutFx(at_ms=6000, name="fadeblack", duration_ms=300),
        ],
    )


def _pure_three_scene_image_timeline() -> Timeline:
    """Fast pure-memory 3-scene 9000ms timeline for unit & keyboard reducer tests."""
    assets = [
        Asset(
            id=f"img_{idx}",
            kind="image",
            path=f"img_{idx}.png",
            sha256=f"{idx + 1}" * 64,
            provenance=Provenance(source="procedural", license="CC0-1.0"),
        )
        for idx in range(3)
    ]
    items: list[VisualClip | AudioClip | Caption | Card] = [
        VisualClip(asset_id="img_0", start_ms=0, duration_ms=3000, motion="zoom_in"),
        VisualClip(asset_id="img_1", start_ms=3000, duration_ms=3000, motion="none"),
        VisualClip(asset_id="img_2", start_ms=6000, duration_ms=3000, motion="zoom_out"),
        Caption(
            text="Alpha bravo charlie delta",
            start_ms=100,
            duration_ms=2600,
            words=[
                CaptionWord(text="Alpha", start_ms=100, end_ms=700),
                CaptionWord(text="bravo", start_ms=700, end_ms=1300),
                CaptionWord(text="charlie", start_ms=1300, end_ms=2000),
                CaptionWord(text="delta", start_ms=2000, end_ms=2700),
            ],
        ),
        Caption(
            text="Echo foxtrot golf hotel",
            start_ms=3200,
            duration_ms=2400,
            words=[
                CaptionWord(text="Echo", start_ms=3200, end_ms=3800),
                CaptionWord(text="foxtrot", start_ms=3800, end_ms=4400),
                CaptionWord(text="golf", start_ms=4400, end_ms=5000),
                CaptionWord(text="hotel", start_ms=5000, end_ms=5600),
            ],
        ),
        Caption(
            text="India juliet kilo",
            start_ms=6200,
            duration_ms=2200,
            words=[
                CaptionWord(text="India", start_ms=6200, end_ms=6900),
                CaptionWord(text="juliet", start_ms=6900, end_ms=7600),
                CaptionWord(text="kilo", start_ms=7600, end_ms=8400),
            ],
        ),
        Card(
            role="sources",
            heading="Sources",
            lines=["First-party benchmark"],
            start_ms=6500,
            duration_ms=2000,
        ),
    ]
    return Timeline(
        width=1080,
        height=1920,
        fps=30,
        duration_ms=9000,
        assets=assets,
        items=items,
        cuts=[
            CutFx(at_ms=3000, name="fade", duration_ms=400),
            CutFx(at_ms=6000, name="dissolve", duration_ms=400),
        ],
    )


def test_snap_to_frame_and_validation_bounds() -> None:
    assert MIN_CLIP_MS == 200
    assert snap_to_frame_ms(0, 30) == 0
    assert snap_to_frame_ms(500, 30) == 500
    assert snap_to_frame_ms(33, 30) == 33
    assert snap_to_frame_ms(1000, 30) == 1000

    tl = _pure_three_scene_image_timeline()

    for bad_op in [
        TrimClipOp(scene_index=9, trim_in_ms=100),
        TrimClipOp(scene_index=-1, trim_in_ms=100),
        TrimClipOp(scene_index=0, trim_in_ms=2850, trim_out_ms=0),
        SplitClipOp(scene_index=0, split_offset_ms=100),
        SplitClipOp(scene_index=0, split_offset_ms=2900),
        SplitClipOp(scene_index=5, split_offset_ms=1000),
        SetSceneDurationOp(scene_index=0, duration_ms=150),
        SetSceneDurationOp(scene_index=4, duration_ms=1000),
    ]:
        with pytest.raises(TimelineEditorError) as exc_info:
            apply_timeline_ops(tl, [bad_op])
        assert exc_info.value.status_code == 422


def test_trim_clip_op_ripple_shifts_downstream_visuals_captions_cards_and_cuts() -> None:
    tl = _pure_three_scene_image_timeline()
    before_dump = tl.model_dump()

    edited = apply_timeline_ops(
        tl,
        [TrimClipOp(scene_index=0, trim_in_ms=600, trim_out_ms=400)],
    )
    # Input timeline is never mutated
    assert tl.model_dump() == before_dump

    assert edited.duration_ms == 8000
    visuals = edited.visuals()
    assert [(v.start_ms, v.duration_ms) for v in visuals] == [
        (0, 2000),
        (2000, 3000),
        (5000, 3000),
    ]
    assert [c.at_ms for c in edited.cuts] == [2000, 5000]

    caps = edited.captions()
    assert len(caps) == 3
    # Scene 0 caption: 'Alpha' (100..700) clipped to 0..100, remaining words shifted left by 600ms,
    # and 'delta' (2000..2700 -> 1400..2000) clamped cleanly to trimmed scene end 2000ms.
    assert caps[0].start_ms == 0
    assert caps[0].start_ms + caps[0].duration_ms == 2000
    # Downstream captions & cards shifted by -1000ms
    assert caps[1].start_ms == 2200
    assert caps[1].words is not None
    assert caps[1].words[0].start_ms == 2200
    assert caps[2].start_ms == 5200
    assert edited.cards()[0].start_ms == 5500


def test_split_clip_op_partitions_straddling_caption_and_words_without_dropping_any() -> None:
    tl = _pure_three_scene_image_timeline()
    # Split scene 1 (3000..6000) at offset 1400ms -> absolute cut at 4400ms!
    # Scene 1 caption has words: Echo(3200..3800), foxtrot(3800..4400), golf(4400..5000), hotel(5000..5600)
    edited = apply_timeline_ops(
        tl,
        [SplitClipOp(scene_index=1, split_offset_ms=1400)],
    )
    assert edited.duration_ms == 9000
    visuals = edited.visuals()
    assert len(visuals) == 4
    assert [(v.start_ms, v.duration_ms) for v in visuals] == [
        (0, 3000),
        (3000, 1400),
        (4400, 1600),
        (6000, 3000),
    ]

    caps = edited.captions()
    assert len(caps) == 4
    left_cap, right_cap = caps[1], caps[2]
    assert left_cap.text == "Echo foxtrot"
    assert (left_cap.start_ms, left_cap.start_ms + left_cap.duration_ms) == (3200, 4400)
    assert right_cap.text == "golf hotel"
    assert (right_cap.start_ms, right_cap.start_ms + right_cap.duration_ms) == (4400, 5600)

    all_words = [w.text for c in caps for w in (c.words or [])]
    orig_words = [w.text for c in tl.captions() for w in (c.words or [])]
    assert all_words == orig_words


def test_set_scene_duration_op_stretches_and_shrinks_with_proportional_caption_retiming() -> None:
    tl = _pure_three_scene_image_timeline()

    # Double scene 1 from 3000ms -> 6000ms (+3000ms ripple)
    stretched = apply_timeline_ops(
        tl,
        [SetSceneDurationOp(scene_index=1, duration_ms=6000)],
    )
    assert stretched.duration_ms == 12000
    assert [(v.start_ms, v.duration_ms) for v in stretched.visuals()] == [
        (0, 3000),
        (3000, 6000),
        (9000, 3000),
    ]
    assert [c.at_ms for c in stretched.cuts] == [3000, 9000]
    mid_cap = stretched.captions()[1]
    assert mid_cap.start_ms == 3400
    assert mid_cap.duration_ms == 4800
    assert stretched.captions()[2].start_ms == 9200

    # Shrink scene 1 from 3000ms -> 1500ms (-1500ms ripple)
    shrunk = apply_timeline_ops(
        tl,
        [SetSceneDurationOp(scene_index=1, duration_ms=1500)],
    )
    assert shrunk.duration_ms == 7500
    assert [(v.start_ms, v.duration_ms) for v in shrunk.visuals()] == [
        (0, 3000),
        (3000, 1500),
        (4500, 3000),
    ]
    assert shrunk.captions()[1].start_ms == 3100
    assert shrunk.captions()[1].duration_ms == 1200
    assert shrunk.captions()[2].start_ms == 4700


def test_keyboard_editor_session_commands_aria_announcements_and_undo_redo() -> None:
    base_tl = _pure_three_scene_image_timeline()
    session = TimelineEditorSession(base_tl)

    snap0 = session.snapshot()
    assert snap0.playhead_ms == 0
    assert snap0.frame_index == 0
    assert snap0.scene_count == 3
    assert snap0.can_undo is False

    # Step 1 frame right (ArrowRight -> frame 1 = 33ms at 30fps), then 1 frame left (ArrowLeft -> 0ms)
    s_right = session.dispatch(KeyboardCommand.from_key("ArrowRight"))
    assert s_right.frame_index == 1
    assert s_right.playhead_ms == 33
    s_left = session.dispatch(KeyboardCommand.from_key("ArrowLeft"))
    assert s_left.playhead_ms == 0

    # Jump next cut -> 3000ms (scene 1), step into scene 1 at 4400ms, split with KeyS!
    s_cut1 = session.dispatch(KeyboardCommand.from_key("ArrowDown"))
    assert s_cut1.playhead_ms == 3000
    assert s_cut1.selected_scene_index == 1

    session.seek_ms(4400)
    s_split = session.dispatch(KeyboardCommand.from_key("KeyS"))
    assert s_split.scene_count == 4
    assert s_split.can_undo is True
    assert s_split.undo_depth == 1
    assert "Split" in s_split.announcement

    # Select scene 0 via Digit1, seek to 500ms, BracketLeft (trim_in_to_playhead), seek to 2100ms, BracketRight!
    session.dispatch(KeyboardCommand.from_key("Digit1"))
    session.seek_ms(500)
    s_trim_in = session.dispatch(KeyboardCommand.from_key("BracketLeft"))
    assert s_trim_in.duration_ms == 8500
    session.seek_ms(2100)
    s_trim_out = session.dispatch(KeyboardCommand.from_key("BracketRight"))
    assert s_trim_out.duration_ms == 8100

    # Nudge selected scene duration +100ms with Equal and -100ms with Minus
    s_plus = session.dispatch(KeyboardCommand.from_key("Equal"))
    assert s_plus.duration_ms == 8200
    s_minus = session.dispatch(KeyboardCommand.from_key("Minus"))
    assert s_minus.duration_ms == 8100
    assert s_minus.undo_depth == 5

    edited_snapshot_tl = session.timeline.model_dump()

    # Undo all 5 mutating steps -> exact base Timeline restored!
    for _ in range(5):
        session.dispatch(KeyboardCommand.from_key("Mod+KeyZ"))
    assert session.snapshot().can_undo is False
    assert session.snapshot().redo_depth == 5
    assert session.timeline.model_dump() == base_tl.model_dump()

    # Redo all 5 steps -> exact edited Timeline restored!
    for _ in range(5):
        session.dispatch(KeyboardCommand.from_key("Mod+Shift+KeyZ"))
    assert session.snapshot().can_redo is False
    assert session.timeline.model_dump() == edited_snapshot_tl


def test_child_job_store_real_mp4_render_hardlink_reuse_and_404_tenant_isolation(
    tmp_path: Path,
) -> None:
    storage_root = tmp_path / "storage"
    parent_assets = storage_root / "parent_job_01" / "assets"
    parent_tl = _build_three_scene_fixture(parent_assets)

    store = TimelineChildJobStore(
        tmp_path / "timeline_jobs.sqlite3",
        allowed_storage_root=storage_root,
    )
    parent_rec = store.register_parent_job(
        tenant_id="tenant_alpha",
        job_id="job_parent_001",
        timeline=parent_tl,
        asset_root=parent_assets,
    )
    assert parent_rec.parent_job_id is None

    # Compound child edit:
    # 1) Trim scene 0 by 500ms in + 500ms out (3000ms -> 2000ms)
    # 2) Split scene 1 at 1500ms into two 1500ms scenes (1a & 1b)
    # 3) Shrink scene 2 (now index 2, i.e. 1b) from 1500ms -> 1200ms
    # Scene 3 (originally scene 2: scene2.mp4 + scene2.wav) is 100% UNTOUCHED!
    child_out = storage_root / "child_job_01"
    ops = [
        TrimClipOp(scene_index=0, trim_in_ms=500, trim_out_ms=500),
        SplitClipOp(scene_index=1, split_offset_ms=1500),
        SetSceneDurationOp(scene_index=2, duration_ms=1200),
    ]
    child_rec = store.save_child_timeline_job(
        tenant_id="tenant_alpha",
        parent_job_id="job_parent_001",
        child_job_id="job_child_001",
        ops=ops,
        out_dir=child_out,
        render_output=True,
    )
    assert child_rec.parent_job_id == "job_parent_001"
    assert child_rec.output_mp4_path is not None
    out_mp4 = Path(child_rec.output_mp4_path)
    assert out_mp4.is_file()

    # Expected total duration: 2000 + 1500 + 1200 + 3000 = 7700ms, 4 visual scenes
    assert child_rec.timeline.duration_ms == 7700
    assert len(child_rec.timeline.visuals()) == 4
    verify_summary = render.verify_output(out_mp4, child_rec.timeline, tolerance_ms=150)
    assert verify_summary["width"] == 1080
    assert verify_summary["height"] == 1920
    assert verify_summary["video_codec"] == "h264"
    assert verify_summary["audio_codec"] == "aac"

    # Untouched scene 2 assets (vid_2 -> scene2.mp4, aud_2 -> scene2.wav) MUST share exact st_ino via os.link!
    child_assets_dir = Path(child_rec.asset_root)
    assert os.stat(child_assets_dir / "scene2.mp4").st_ino == os.stat(parent_assets / "scene2.mp4").st_ino
    assert os.stat(child_assets_dir / "scene2.wav").st_ino == os.stat(parent_assets / "scene2.wav").st_ino
    assert child_rec.hardlinked_asset_count >= 2
    assert child_rec.sliced_asset_count >= 2

    # Sub-clipped scene 0 asset has updated file & sha256 != parent vid_0
    scene0_clip = child_rec.timeline.visuals()[0]
    scene0_asset = child_rec.timeline.asset(scene0_clip.asset_id)
    assert scene0_asset.sha256 != parent_tl.asset("vid_0").sha256
    assert _sha256(child_assets_dir / scene0_asset.path) == scene0_asset.sha256

    children = store.list_child_jobs("tenant_alpha", "job_parent_001")
    assert [c.job_id for c in children] == ["job_child_001"]

    # Strict 404 cross-tenant isolation across every store operation
    with pytest.raises(TimelineJobNotFoundError) as exc_get_parent:
        store.get_timeline_job("tenant_beta", "job_parent_001")
    assert exc_get_parent.value.status_code == 404

    with pytest.raises(TimelineJobNotFoundError) as exc_get_child:
        store.get_timeline_job("tenant_beta", "job_child_001")
    assert exc_get_child.value.status_code == 404

    with pytest.raises(TimelineJobNotFoundError) as exc_list:
        store.list_child_jobs("tenant_beta", "job_parent_001")
    assert exc_list.value.status_code == 404

    with pytest.raises(TimelineJobNotFoundError) as exc_save:
        store.save_child_timeline_job(
            tenant_id="tenant_beta",
            parent_job_id="job_parent_001",
            child_job_id="job_hijack",
            ops=[SetSceneDurationOp(scene_index=0, duration_ms=2500)],
            out_dir=storage_root / "hijack",
            render_output=False,
        )
    assert exc_save.value.status_code == 404

    # Path traversal outside allowed_storage_root rejected with 422
    with pytest.raises(TimelineEditorError) as exc_trav:
        store.save_child_timeline_job(
            tenant_id="tenant_alpha",
            parent_job_id="job_parent_001",
            child_job_id="job_escape",
            ops=[SetSceneDurationOp(scene_index=0, duration_ms=2500)],
            out_dir=storage_root / ".." / "escaped_out",
            render_output=False,
        )
    assert exc_trav.value.status_code == 422

    # Direct materialize_edited_assets check
    direct_dir = storage_root / "direct_mat"
    edited_pure = apply_timeline_ops(parent_tl, [TrimClipOp(scene_index=0, trim_in_ms=400)])
    mat_res = materialize_edited_assets(
        parent_tl=parent_tl,
        edited_tl=edited_pure,
        parent_asset_root=parent_assets,
        child_asset_root=direct_dir,
    )
    assert mat_res.hardlinked_count >= 4
    assert mat_res.sliced_count >= 2


def test_split_caption_without_word_timings_and_edits_interop() -> None:
    tl = _pure_three_scene_image_timeline().model_copy(
        deep=True,
        update={
            "items": [
                VisualClip(asset_id="img_0", start_ms=0, duration_ms=3000, motion="none"),
                VisualClip(asset_id="img_1", start_ms=3000, duration_ms=3000, motion="none"),
                VisualClip(asset_id="img_2", start_ms=6000, duration_ms=3000, motion="none"),
                Caption(text="One two three four", start_ms=3200, duration_ms=2000, words=None),
            ]
        },
    )
    split_tl = apply_timeline_ops(tl, [SplitClipOp(scene_index=1, split_offset_ms=1200)])
    caps = split_tl.captions()
    assert len(caps) == 2
    assert f"{caps[0].text} {caps[1].text}" == "One two three four"

    # Interoperates cleanly with canonical edits.apply_edits
    recaptioned = edits.apply_edits(
        split_tl,
        edits.EditRequest(captions=[edits.CaptionEdit(index=0, text="Updated left cue")]),
    )
    assert recaptioned.captions()[0].text == "Updated left cue"


def test_effects_ripple_remapping_and_frame_snapping() -> None:
    base = _pure_three_scene_image_timeline()
    fx = Effects(
        seed="seed_01",
        assets=[
            EffectAsset(
                id="fx_tr_1",
                kind="transition",
                path="tr.mp4",
                sha256="a" * 64,
                duration_ms=500,
                provenance=Provenance(source="pack", license="proprietary"),
            ),
            EffectAsset(
                id="fx_sfx_1",
                kind="sfx",
                path="whoosh.wav",
                sha256="b" * 64,
                duration_ms=400,
                provenance=Provenance(source="pack", license="proprietary"),
            ),
        ],
        transitions=[TransitionFx(asset_id="fx_tr_1", start_ms=5800, duration_ms=400, blend="screen")],
        sfx=[SfxFx(asset_id="fx_sfx_1", start_ms=5850, duration_ms=300)],
    )
    tl = base.model_copy(deep=True, update={"effects": fx})
    trimmed = apply_timeline_ops(
        tl,
        [TrimClipOp(scene_index=0, trim_in_ms=512, snap_to_frames=True)],
    )
    # 512ms snaps to 500ms (15 frames at 30fps) -> total 8500ms, downstream fx shifted by -500ms
    assert trimmed.duration_ms == 8500
    assert trimmed.effects is not None
    assert trimmed.effects.transitions[0].start_ms == 5300
    assert trimmed.effects.sfx[0].start_ms == 5350


def test_session_home_end_and_empty_undo_redo_guards() -> None:
    session = TimelineEditorSession(_pure_three_scene_image_timeline())
    with pytest.raises(TimelineEditorError):
        session.dispatch(KeyboardCommand.from_key("Mod+KeyZ"))
    with pytest.raises(TimelineEditorError):
        session.dispatch(KeyboardCommand.from_key("Mod+Shift+KeyZ"))
    with pytest.raises(TimelineEditorError):
        KeyboardCommand.from_key("UnknownShortcut")

    end_snap = session.dispatch(KeyboardCommand.from_key("End"))
    assert end_snap.playhead_ms == 9000
    home_snap = session.dispatch(KeyboardCommand.from_key("Home"))
    assert home_snap.playhead_ms == 0
