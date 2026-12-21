"""Verify source motion, alpha graphics, transitions, captions and sound in one worker output."""

import shutil
import struct
import uuid

import pytest
from PIL import Image, ImageDraw

from tests._creative_motion_evidence import _decode, assert_stereo_cues
from tests.test_creative_alpha_overlay import _ff
from tests.test_creative_motion_worker import _upload_tone
from tests.test_creative_video_stage import _upload
from video_studio.db import session_scope
from video_studio.graphics.creative_spec import CreativeSpec
from video_studio.graphics.motion_audio import AudioCue
from video_studio.graphics.motion_worker import render_creative_motion
from video_studio.graphics.render import browser_status
from video_studio.graphics.video_stage import VideoStageError
from video_studio.timeline import (
    Asset,
    AudioClip,
    Caption,
    CaptionFont,
    CaptionStyle,
    CutFx,
    Effects,
    Provenance,
    Timeline,
    VisualClip,
)

SIZE = (288, 512)
FPS = 24
FRAMES = 48


def _overlay():
    return CreativeSpec.model_validate(
        {
            "width": SIZE[0],
            "height": SIZE[1],
            "fps": FPS,
            "frame_count": FRAMES,
            "background": "#00000000",
            "layers": [
                {
                    "kind": "rectangle",
                    "id": "lower-third",
                    "width": 32,
                    "height": 18,
                    "color": "#00FF00",
                    "end_frame": FRAMES,
                    "keyframes": [{"frame": 0, "x": 20, "y": 340}, {"frame": FRAMES - 1, "x": 208, "y": 340}],
                }
            ],
        }
    )


def _video_upload(db, data_dir, tenant, path, color, count):
    payload = bytearray()
    for frame in range(count):
        image = Image.new("RGB", SIZE, color)
        left = 16 + 4 * frame
        ImageDraw.Draw(image).rectangle((left, 48, left + 15, 63), fill="white")
        payload.extend(image.tobytes())
    _ff(
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        "288x512",
        "-r",
        FPS,
        "-i",
        "pipe:0",
        "-an",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-threads",
        1,
        path,
        payload=bytes(payload),
    )
    uid, ref, _ = _upload(
        db,
        data_dir,
        tenant,
        path.read_bytes(),
        width=SIZE[0],
        height=SIZE[1],
        duration_ms=round(count * 1000 / FPS),
        has_audio=False,
    )
    return Asset(
        id=uid,
        kind="video",
        path="untrusted-placeholder.mp4",
        sha256=ref.sha256,
        provenance=Provenance(source="upload", license="user"),
    )


def _picture(assets):
    return Timeline(
        width=SIZE[0],
        height=SIZE[1],
        fps=FPS,
        duration_ms=2000,
        assets=assets,
        items=[
            VisualClip(asset_id=a.id, start_ms=i * 1000, duration_ms=1000, motion="none") for i, a in enumerate(assets)
        ]
        + [Caption(text="Listen", start_ms=500, duration_ms=1000)],
        cuts=[CutFx(at_ms=1000, name="fade", duration_ms=500)],
        caption_style=CaptionStyle(font_size=32, y_ratio=0.47),
    )


def _assert_picture_samples(ffmpeg, path):
    rgb = _decode(ffmpeg, path, ["-map", "0:v:0", "-fps_mode", "passthrough", "-pix_fmt", "rgb24", "-f", "rawvideo"])
    stride = SIZE[0] * SIZE[1] * 3
    assert len(rgb) == FRAMES * stride
    for frame in range(FRAMES):
        image = Image.frombytes("RGB", SIZE, rgb[frame * stride : (frame + 1) * stride])
        # The lower third moves across both sources and through the dissolve.
        greens = [x for x in range(SIZE[0]) if image.getpixel((x, 348))[1] > 170]
        assert 30 <= len(greens) <= 34
        assert sum(greens) / len(greens) == pytest.approx(35.5 + 4 * frame, abs=1.5)
        red, _, blue = image.getpixel((250, 20))
        blend = min(1, max(0, (frame - 18) / 12))
        assert red == pytest.approx(235 * (1 - blend), abs=22)
        assert blue == pytest.approx(235 * blend, abs=22)
        if frame <= 18 or frame >= 30:
            whites = [x for x in range(SIZE[0]) if min(image.getpixel((x, 56))) > 180]
            assert len(whites) >= 14
            source_frame = frame if frame <= 18 else frame - 24
            assert sum(whites) / len(whites) == pytest.approx(23.5 + 4 * source_frame, abs=1.5)
        if frame in (4, 16, 32, 40):
            caption = image.crop((20, 185, 268, 310))
            white = sum(min(pixel) > 185 for pixel in struct.iter_unpack("BBB", caption.tobytes()))
            assert (white > 100) == (12 <= frame < 36)


@pytest.mark.db
@pytest.mark.render
def test_real_footage_worker(make_tenant, data_dir, tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg and ffprobe required")
    ready, reason = browser_status()
    if not ready:
        pytest.skip(reason)
    tenant = uuid.UUID(make_tenant()[0])
    out = tmp_path / "publish" / "integrated-footage.mp4"
    with session_scope() as db:
        red = _video_upload(db, data_dir, tenant, tmp_path / "red.mp4", (235, 0, 0), 30)
        blue = _video_upload(db, data_dir, tenant, tmp_path / "blue.mp4", (0, 0, 235), 24)
        picture = _picture([red, blue])
        first, first_hash = _upload_tone(db, data_dir, tenant, 440)
        second, second_hash = _upload_tone(db, data_dir, tenant, 880)
        cues = [
            AudioCue(asset_id=first, asset_sha256=first_hash, start_frame=6, end_frame=18),
            AudioCue(asset_id=second, asset_sha256=second_hash, start_frame=30, end_frame=42, gain_db=-6),
        ]
        assert (
            render_creative_motion(db, tenant, data_dir, out, _overlay(), cues, footage_timeline=picture, timeout_s=60)
            == out
        )
    assert list(out.parent.iterdir()) == [out]
    assert all(asset.path == "untrusted-placeholder.mp4" for asset in picture.assets)
    _assert_picture_samples(ffmpeg, out)
    assert_stereo_cues(_decode(ffmpeg, out, ["-map", "0:a:0", "-c:a", "pcm_s16le", "-f", "wav"]))


@pytest.mark.db
@pytest.mark.render
@pytest.mark.parametrize("case", ["other_tenant", "short_transition_tail"])
def test_footage_failure_preserves_output(make_tenant, data_dir, tmp_path, monkeypatch, case):
    tenant = uuid.UUID(make_tenant()[0])
    owner = uuid.UUID(make_tenant()[0]) if case == "other_tenant" else tenant
    out = tmp_path / "publish" / "existing.mp4"
    out.parent.mkdir()
    out.write_bytes(b"previous video")
    monkeypatch.setattr("video_studio.graphics.motion_worker.render_scene", lambda *a, **kw: pytest.fail("capture ran"))
    with session_scope() as db:
        red_count = 29 if case == "short_transition_tail" else 30
        red = _video_upload(db, data_dir, owner, tmp_path / "red.mp4", "red", red_count)
        blue = _video_upload(db, data_dir, tenant, tmp_path / "blue.mp4", "blue", 24)
        with pytest.raises(VideoStageError):
            render_creative_motion(db, tenant, data_dir, out, _overlay(), footage_timeline=_picture([red, blue]))
    assert out.read_bytes() == b"previous video"
    assert list(out.parent.iterdir()) == [out]


@pytest.mark.parametrize(
    "case",
    ["clock", "canvas", "audio", "font", "effects", "extra_asset", "unused_audio", "motion", "cut", "duplicate_cut"],
)
def test_footage_plan_refused_before_io(tmp_path, case):
    def asset():
        return Asset(
            id=str(uuid.uuid4()),
            kind="video",
            path="ignored.mp4",
            sha256="a" * 64,
            provenance=Provenance(source="upload", license="user"),
        )

    picture = _picture([asset(), asset()])
    if case == "clock":
        picture.fps = 30
    elif case == "canvas":
        picture.width += 2
    elif case == "audio":
        picture.items.append(AudioClip(asset_id=picture.assets[0].id, start_ms=0, duration_ms=100))
    elif case == "font":
        picture.caption_font = CaptionFont(id="test", name="test", path="unbound.ttf", sha256="b" * 64)
    elif case == "effects":
        picture.effects = Effects(seed="test", assets=[])
    elif case == "extra_asset":
        picture.assets.append(asset())
    elif case == "unused_audio":
        picture.assets[0].kind = "audio"
    elif case == "motion":
        picture.visuals()[0].motion = "pan_left"
    elif case == "cut":
        picture.cuts[0].at_ms = 900
    else:
        picture.cuts.append(picture.cuts[0])
    out = tmp_path / "existing.mp4"
    out.write_bytes(b"previous video")
    with pytest.raises(ValueError, match="footage|transition"):
        render_creative_motion(None, uuid.uuid4(), tmp_path, out, _overlay(), footage_timeline=picture)
    assert out.read_bytes() == b"previous video"
    assert list(tmp_path.iterdir()) == [out]
