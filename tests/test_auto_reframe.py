from __future__ import annotations

import ast
import importlib
import inspect
import json
import math
import shutil
import struct
import subprocess
import sys
import types
import uuid
import wave
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image, ImageDraw
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from video_studio.db import Batch, ChannelProfile, Job, Tenant, Upload, utcnow


def _ar() -> Any:
    return importlib.import_module("video_studio.auto_reframe")


def _draw_two_person_frame(
    t_sec: float,
    *,
    width: int = 1920,
    height: int = 1080,
) -> Image.Image:
    """Render one 1920x1080 studio frame with Speaker A (left, cyan) and Speaker B (right, amber)."""
    img = Image.new("RGB", (width, height), (30, 41, 59))
    draw = ImageDraw.Draw(img)

    # Subtle studio backdrop panels (non-skin slate/indigo hues)
    draw.rectangle([0, 0, width, 120], fill=(15, 23, 42))
    draw.rectangle([0, 780, width, height], fill=(22, 30, 46))
    draw.line([(width // 2, 140), (width // 2, 760)], fill=(51, 65, 85), width=4)

    # Speaker A (left: x=420, y=440, Cyan shirt #06B6D4) speaks for t in [0.0, 3.0)
    # Speaker B (right: x=1500, y=440, Amber shirt #F59E0B) speaks for t in [3.0, 6.0]
    a_speaking = t_sec < 3.0
    b_speaking = t_sec >= 3.0
    phase = 0.5 * (1.0 + math.sin(2.0 * math.pi * 6.0 * t_sec))

    speakers = [
        (420, 440, (224, 172, 138), (6, 182, 212), a_speaking),
        (1500, 440, (212, 158, 122), (245, 158, 11), b_speaking),
    ]
    for cx, cy, skin_rgb, shirt_rgb, is_active in speakers:
        # Torso / shoulders
        draw.rounded_rectangle([cx - 190, cy + 125, cx + 190, cy + 430], radius=48, fill=shirt_rgb)
        # Neck (small skin connector)
        draw.rectangle([cx - 36, cy + 85, cx + 36, cy + 140], fill=skin_rgb)
        # Head oval
        draw.ellipse([cx - 95, cy - 125, cx + 95, cy + 110], fill=skin_rgb)
        # Hair cap (dark slate-brown, non-skin)
        draw.pieslice([cx - 98, cy - 135, cx + 98, cy - 10], start=180, end=360, fill=(28, 32, 42))
        # Eyes & brows
        for ex in (cx - 36, cx + 36):
            draw.rectangle([ex - 18, cy - 42, ex + 18, cy - 34], fill=(35, 35, 45))
            draw.ellipse([ex - 12, cy - 24, ex + 12, cy - 4], fill=(245, 247, 250))
            draw.ellipse([ex - 6, cy - 19, ex + 6, cy - 9], fill=(20, 24, 32))
        # Mouth: opens & closes strongly when speaking, closed line when silent
        mouth_y = cy + 52
        if is_active:
            open_h = int(round(6 + 26 * phase))
            draw.rounded_rectangle(
                [cx - 38, mouth_y - open_h // 2, cx + 38, mouth_y + open_h // 2],
                radius=8,
                fill=(24, 14, 18),
            )
            if open_h >= 16:
                draw.rectangle(
                    [cx - 28, mouth_y - open_h // 2 + 2, cx + 28, mouth_y - open_h // 2 + 7], fill=(242, 242, 246)
                )
        else:
            draw.rectangle([cx - 30, mouth_y - 3, cx + 30, mouth_y + 3], fill=(120, 74, 68))

    return img


def _synthesize_two_person_landscape_mp4(out_mp4: Path, *, duration_s: float = 6.0, fps: int = 30) -> Path:
    ffmpeg_exe = shutil.which("ffmpeg")
    assert ffmpeg_exe is not None
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    wav_tmp = out_mp4.with_suffix(".speech.wav")

    sr = 48_000
    total_samples = int(round(duration_s * sr))
    pcm = bytearray(total_samples * 2)
    for i in range(total_samples):
        t = i / sr
        freq = 185.0 if t < duration_s / 2.0 else 235.0
        val = int(round(0.28 * math.sin(2.0 * math.pi * freq * t) * 32767.0))
        struct.pack_into("<h", pcm, i * 2, val)

    with wave.open(str(wav_tmp), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(pcm))

    total_frames = int(round(duration_s * fps))
    proc = subprocess.Popen(
        [
            ffmpeg_exe,
            "-nostdin",
            "-hide_banner",
            "-v",
            "error",
            "-y",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-s",
            "1920x1080",
            "-r",
            str(fps),
            "-i",
            "pipe:0",
            "-i",
            str(wav_tmp),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-threads",
            "2",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-r",
            str(fps),
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            "48000",
            "-movflags",
            "+faststart",
            str(out_mp4),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert proc.stdin is not None
        for f_idx in range(total_frames):
            frame_img = _draw_two_person_frame(f_idx / fps)
            proc.stdin.write(frame_img.tobytes())
        proc.stdin.close()
        proc.stdin = None
        _, stderr = proc.communicate(timeout=120)
        assert proc.returncode == 0, stderr.decode(errors="replace")
    finally:
        wav_tmp.unlink(missing_ok=True)
    return out_mp4


def _synthesize_faceless_landscape_mp4(out_mp4: Path, *, duration_s: float = 3.0, fps: int = 30) -> Path:
    ffmpeg_exe = shutil.which("ffmpeg")
    assert ffmpeg_exe is not None
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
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
            f"color=c=0x0F172A:s=1920x1080:r={fps}:d={duration_s:.4f}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=330:sample_rate=48000:duration={duration_s:.4f}",
            "-vf",
            "drawbox=x=120:y=180:w=1680:h=320:color=0x0284C7:t=fill,"
            "drawbox=x=240:y=560:w=1440:h=280:color=0x14B8A6:t=fill,format=yuv420p",
            "-threads",
            "2",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-ar",
            "48000",
            str(out_mp4),
        ],
        capture_output=True,
        check=True,
        timeout=60,
    )
    return out_mp4


def _grab_rgb_frame(mp4_path: Path, timestamp_s: float, out_png: Path) -> np.ndarray:
    ffmpeg_exe = shutil.which("ffmpeg")
    assert ffmpeg_exe is not None
    subprocess.run(
        [
            ffmpeg_exe,
            "-nostdin",
            "-hide_banner",
            "-v",
            "error",
            "-y",
            "-ss",
            f"{timestamp_s:.4f}",
            "-i",
            str(mp4_path),
            "-frames:v",
            "1",
            str(out_png),
        ],
        capture_output=True,
        check=True,
        timeout=30,
    )
    with Image.open(out_png) as im:
        return np.asarray(im.convert("RGB"), dtype=np.uint8)


def test_auto_reframe_uses_run_bounded_and_never_preexec_fn() -> None:
    ar = _ar()
    src = inspect.getsource(ar)
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg == "preexec_fn":
            pytest.fail("auto_reframe.py must not use preexec_fn; use video_studio.proc.run_bounded")
        if isinstance(node, ast.Attribute) and node.attr == "Popen":
            pytest.fail("auto_reframe.py must not call subprocess.Popen directly; use video_studio.proc.run_bounded")
    assert "run_bounded" in src


def test_reframe_status_and_resolve_detector(monkeypatch: pytest.MonkeyPatch) -> None:
    ar = _ar()
    monkeypatch.setitem(sys.modules, "mediapipe", None)
    monkeypatch.setattr(ar.importlib.util, "find_spec", lambda name: None if name == "mediapipe" else True)

    status_info = ar.reframe_status()
    assert status_info["default_output_resolution"] == [1080, 1920]
    assert status_info["default_fps"] == 30
    assert status_info["detectors"]["mediapipe"]["license"] == "Apache-2.0"
    assert status_info["detectors"]["mediapipe"]["available"] is False
    assert status_info["detectors"]["builtin"]["available"] is True
    assert status_info["default_detector"] == "builtin_skin_speaker"

    assert ar.resolve_face_detector("auto").name == "builtin_skin_speaker"
    assert ar.resolve_face_detector("builtin").name == "builtin_skin_speaker"
    with pytest.raises(ar.ReframeDetectorUnavailableError):
        ar.resolve_face_detector("mediapipe")
    with pytest.raises(ValueError, match="unsupported detector"):
        ar.resolve_face_detector("unknown")  # type: ignore[arg-type]


def test_mediapipe_and_builtin_face_detectors(monkeypatch: pytest.MonkeyPatch) -> None:
    ar = _ar()
    assert issubclass(ar.ReframeDetectorUnavailableError, ImportError)
    assert issubclass(ar.ReframeResourceNotFoundError, LookupError)

    # Without mediapipe installed, explicit MediaPipeFaceDetector() raises ReframeDetectorUnavailableError
    monkeypatch.setitem(sys.modules, "mediapipe", None)
    with pytest.raises(ar.ReframeDetectorUnavailableError):
        ar.MediaPipeFaceDetector()

    # default_face_detector() falls back cleanly to BuiltinSpeakerFaceDetector when mediapipe is unavailable
    det_default = ar.default_face_detector()
    assert det_default.name == "builtin_skin_speaker"

    # Injected fake mediapipe module exercises MediaPipeFaceDetector bbox normalization & mouth activity
    class _FakeBBox:
        def __init__(self, xmin: float, ymin: float, width: float, height: float) -> None:
            self.xmin = xmin
            self.ymin = ymin
            self.width = width
            self.height = height

    class _FakeLoc:
        def __init__(self, bbox: _FakeBBox) -> None:
            self.relative_bounding_box = bbox

    class _FakeDet:
        def __init__(self, xmin: float, ymin: float, w: float, h: float, score: float) -> None:
            self.location_data = _FakeLoc(_FakeBBox(xmin, ymin, w, h))
            self.score = [score]

    class _FakeMPFaceDetection:
        def __init__(self, min_detection_confidence: float = 0.5, model_selection: int = 0) -> None:
            self.min_detection_confidence = min_detection_confidence

        def process(self, rgb_frame: np.ndarray) -> Any:
            return types.SimpleNamespace(
                detections=[
                    _FakeDet(0.16, 0.28, 0.12, 0.22, 0.92),
                    _FakeDet(0.72, 0.28, 0.12, 0.22, 0.91),
                ]
            )

    fake_mp = types.SimpleNamespace(
        solutions=types.SimpleNamespace(face_detection=types.SimpleNamespace(FaceDetection=_FakeMPFaceDetection))
    )
    mp_det = ar.MediaPipeFaceDetector(mp_module=fake_mp)
    assert mp_det.name == "mediapipe"

    f0 = np.asarray(_draw_two_person_frame(0.00), dtype=np.uint8)
    f1 = np.asarray(_draw_two_person_frame(0.08), dtype=np.uint8)
    mp_faces = mp_det.detect_frame(f1, prev_rgb_frame=f0, timestamp_s=0.08)
    assert len(mp_faces) == 2
    left_mp, right_mp = sorted(mp_faces, key=lambda d: d.x_center_norm)
    assert left_mp.speaker_activity > right_mp.speaker_activity + 1.0

    # Also exercise mediapipe.tasks.vision.FaceDetector API path
    class _FakeTasksFaceDetector:
        def __init__(self, min_detection_confidence: float = 0.5) -> None:
            self.min_detection_confidence = min_detection_confidence

        def detect(self, mp_image: Any) -> Any:
            arr = getattr(mp_image, "data", mp_image)
            ih, iw = arr.shape[:2]
            return types.SimpleNamespace(
                detections=[
                    types.SimpleNamespace(
                        bounding_box=types.SimpleNamespace(
                            origin_x=int(0.16 * iw),
                            origin_y=int(0.28 * ih),
                            width=int(0.12 * iw),
                            height=int(0.22 * ih),
                        ),
                        categories=[types.SimpleNamespace(score=0.94)],
                    ),
                    types.SimpleNamespace(
                        bounding_box=types.SimpleNamespace(
                            origin_x=int(0.72 * iw),
                            origin_y=int(0.28 * ih),
                            width=int(0.12 * iw),
                            height=int(0.22 * ih),
                        ),
                        categories=[types.SimpleNamespace(score=0.90)],
                    ),
                ]
            )

    fake_tasks_mp = types.SimpleNamespace(
        ImageFormat=types.SimpleNamespace(SRGB="srgb"),
        Image=lambda image_format, data: types.SimpleNamespace(image_format=image_format, data=data),
        tasks=types.SimpleNamespace(vision=types.SimpleNamespace(FaceDetector=_FakeTasksFaceDetector)),
    )
    mp_tasks_det = ar.MediaPipeFaceDetector(mp_module=fake_tasks_mp)
    tasks_faces = mp_tasks_det.detect_frame(f1, prev_rgb_frame=f0, timestamp_s=0.08)
    assert len(tasks_faces) == 2
    left_t, right_t = sorted(tasks_faces, key=lambda d: d.x_center_norm)
    assert left_t.speaker_activity > right_t.speaker_activity + 1.0

    # Real BuiltinSpeakerFaceDetector detects both Speaker A and Speaker B and ranks active speaker higher
    builtin = ar.BuiltinSpeakerFaceDetector()
    faces_a = builtin.detect_frame(f1, prev_rgb_frame=f0, timestamp_s=0.08)
    assert len(faces_a) >= 2
    left_b, right_b = (
        sorted(faces_a, key=lambda d: d.x_center_norm)[0],
        sorted(faces_a, key=lambda d: d.x_center_norm)[-1],
    )
    assert left_b.x_center_norm == pytest.approx(420 / 1920, abs=0.06)
    assert right_b.x_center_norm == pytest.approx(1500 / 1920, abs=0.06)
    assert left_b.speaker_activity > right_b.speaker_activity + 1.0

    f_b0 = np.asarray(_draw_two_person_frame(3.50), dtype=np.uint8)
    f_b1 = np.asarray(_draw_two_person_frame(3.58), dtype=np.uint8)
    faces_b = builtin.detect_frame(f_b1, prev_rgb_frame=f_b0, timestamp_s=3.58)
    left_b2, right_b2 = (
        sorted(faces_b, key=lambda d: d.x_center_norm)[0],
        sorted(faces_b, key=lambda d: d.x_center_norm)[-1],
    )
    assert right_b2.speaker_activity > left_b2.speaker_activity + 1.0


def test_faceless_landscape_falls_back_to_center_crop_and_merges_verify_json(tmp_path: Path) -> None:
    ar = _ar()
    src_mp4 = _synthesize_faceless_landscape_mp4(tmp_path / "faceless_16_9.mp4", duration_s=3.0, fps=30)
    out_mp4 = tmp_path / "faceless_9_16.mp4"
    verify_path = tmp_path / "verify.json"
    verify_path.write_text(json.dumps({"existing_check": "preserved_value"}, indent=2), encoding="utf-8")

    report = ar.reframe_landscape_to_vertical(
        src_mp4,
        out_mp4,
        verify_json_path=verify_path,
        detector=ar.BuiltinSpeakerFaceDetector(),
    )
    assert report.plan.mode == "center_fallback"
    assert report.plan.fallback_center_crop is True
    assert report.plan.fallback_reason == "no_face_detected"
    assert abs(report.output_duration_ms - 3000) <= 150

    center_x = (report.plan.scaled_width - 1080) // 2
    assert all(kf.crop_x == center_x for kf in report.plan.keyframes)

    verify_data = json.loads(verify_path.read_text(encoding="utf-8"))
    assert verify_data["existing_check"] == "preserved_value"
    assert verify_data["reframe"]["mode"] == "center_fallback"
    assert verify_data["reframe"]["fallback_center_crop"] is True
    assert verify_data["reframe"]["output_resolution"] == [1080, 1920]

    serialized = ar.plan_to_dict(report.plan, include_keyframes=True)
    assert serialized["mode"] == "center_fallback"
    assert len(serialized["keyframes"]) == len(report.plan.keyframes)


def test_two_person_landscape_active_speaker_reframe_keeps_speaker_in_frame_over_90_pct(
    tmp_path: Path,
) -> None:
    ar = _ar()
    src_mp4 = _synthesize_two_person_landscape_mp4(tmp_path / "two_person_1920x1080.mp4", duration_s=6.0, fps=30)
    out_mp4 = tmp_path / "reframed_1080x1920.mp4"
    verify_path = tmp_path / "verify.json"

    report = ar.reframe_landscape_to_vertical(
        src_mp4,
        out_mp4,
        verify_json_path=verify_path,
        detector=ar.BuiltinSpeakerFaceDetector(),
    )
    assert report.plan.mode == "face_tracked"
    assert report.plan.fallback_center_crop is False
    assert report.plan.speaker_in_frame_ratio >= 0.90
    assert abs(report.output_duration_ms - 6000) <= 150

    ffprobe_exe = shutil.which("ffprobe")
    assert ffprobe_exe is not None
    probe_proc = subprocess.run(
        [
            ffprobe_exe,
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,codec_name,width,height,r_frame_rate,pix_fmt:format=duration",
            "-of",
            "json",
            str(out_mp4),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    probe_json = json.loads(probe_proc.stdout)
    v_stream = next(s for s in probe_json["streams"] if s["codec_type"] == "video")
    a_stream = next(s for s in probe_json["streams"] if s["codec_type"] == "audio")
    assert (v_stream["width"], v_stream["height"]) == (1080, 1920)
    assert v_stream["r_frame_rate"] == "30/1"
    assert v_stream["codec_name"] == "h264"
    assert v_stream["pix_fmt"] == "yuv420p"
    assert a_stream["codec_name"] == "aac"

    # Ground-truth active speaker face center in cover-scaled coordinates:
    # Speaker A (x=420/1920) for t < 3.0s, Speaker B (x=1500/1920) for t >= 3.0s
    scale_x = report.plan.scaled_width / 1920.0
    kfs = report.plan.keyframes
    assert len(kfs) >= 20
    in_frame_hits = 0
    for kf in kfs:
        gt_x = (420.0 if kf.timestamp_s < 3.0 else 1500.0) * scale_x
        if kf.crop_x <= gt_x <= kf.crop_x + 1080:
            in_frame_hits += 1
    gt_in_frame_ratio = in_frame_hits / len(kfs)
    assert gt_in_frame_ratio >= 0.90, f"expected >= 90% ground-truth speaker-in-frame, got {gt_in_frame_ratio:.2%}"

    # Verify smooth camera pan (no single-step teleportation between 207 and 2127)
    max_step_dx = max(abs(b.crop_x - a.crop_x) for a, b in zip(kfs, kfs[1:], strict=False))
    assert 40 < max_step_dx < 900, f"expected smooth multi-frame pan, got max_step_dx={max_step_dx}"

    # Decode actual output MP4 frames across both speakers' turns and verify active speaker shirt color is centered!
    sample_checks = [
        (0.5, "cyan"),
        (1.5, "cyan"),
        (2.5, "cyan"),
        (3.8, "amber"),
        (4.5, "amber"),
        (5.5, "amber"),
    ]
    decoded_hits = 0
    for ts, expected_shirt in sample_checks:
        rgb = _grab_rgb_frame(out_mp4, ts, tmp_path / f"frame_{ts:.1f}.png")
        assert rgb.shape == (1920, 1080, 3)
        # Torso region centered horizontally in 1080x1920 output (x in 340..740, y in 1050..1450)
        torso_roi = rgb[1050:1450, 340:740].astype(np.int32)
        r_ch, g_ch, b_ch = torso_roi[:, :, 0], torso_roi[:, :, 1], torso_roi[:, :, 2]
        cyan_px = int(np.sum((b_ch > 150) & (g_ch > 130) & (r_ch < 80)))
        amber_px = int(np.sum((r_ch > 180) & (g_ch > 110) & (b_ch < 80)))
        if expected_shirt == "cyan" and cyan_px > 10_000 and cyan_px > amber_px * 5:
            decoded_hits += 1
        elif expected_shirt == "amber" and amber_px > 10_000 and amber_px > cyan_px * 5:
            decoded_hits += 1
    assert decoded_hits / len(sample_checks) >= 0.90


def test_tenant_isolation_404_symlink_escape_and_env_scrub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ar = _ar()
    monkeypatch.setenv("DUMMY_SECRET_CANARY", "reframe-secret-999")
    scrubbed = ar._scrubbed_env()
    assert "DUMMY_SECRET_CANARY" not in scrubbed
    assert set(scrubbed).issubset({"PATH", "TMPDIR", "LANG", "LC_ALL", "HOME"})

    env_exe = shutil.which("env")
    assert env_exe is not None
    proc = ar._run_media_cmd([env_exe], timeout_s=10)
    child_keys = {line.partition("=")[0] for line in proc.stdout.splitlines() if "=" in line}
    assert "DUMMY_SECRET_CANARY" not in child_keys

    engine = create_engine("sqlite:///:memory:")
    for tbl in (
        Tenant.__table__,
        Batch.__table__,
        Upload.__table__,
        ChannelProfile.__table__,
        Job.__table__,
    ):
        tbl.create(engine)

    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()
    job_a = uuid.uuid4()
    job_b = uuid.uuid4()
    upload_a = uuid.uuid4()
    upload_b = uuid.uuid4()
    upload_deleted = uuid.uuid4()
    storage_root = tmp_path / "storage"

    with Session(engine) as session:
        session.add_all(
            [
                Tenant(id=tenant_a, name="Tenant A", plan="pro"),
                Tenant(id=tenant_b, name="Tenant B", plan="pro"),
                Job(id=job_a, tenant_id=tenant_a, topic="Reframe A"),
                Job(id=job_b, tenant_id=tenant_b, topic="Reframe B"),
                Upload(id=upload_a, tenant_id=tenant_a, filename="a.mp4", content_type="video/mp4", size_bytes=1024),
                Upload(id=upload_b, tenant_id=tenant_b, filename="b.mp4", content_type="video/mp4", size_bytes=1024),
                Upload(
                    id=upload_deleted,
                    tenant_id=tenant_a,
                    filename="del.mp4",
                    content_type="video/mp4",
                    size_bytes=1024,
                    deleted_at=utcnow(),
                ),
            ]
        )
        session.commit()

        job_row, target_path = ar.resolve_tenant_reframe_job(
            storage_root,
            tenant_a,
            job_a,
            f"jobs/{job_a}/reframed.mp4",
            session=session,
            upload_id=upload_a,
        )
        assert job_row.id == job_a
        assert target_path == (storage_root.resolve() / str(tenant_a) / "jobs" / str(job_a) / "reframed.mp4")

        # Cross-tenant job_id, cross-tenant upload_id, deleted upload_id, missing job_id -> 404
        for bad_kwargs in (
            {"tenant_id": tenant_a, "job_id": job_b, "upload_id": None},
            {"tenant_id": tenant_a, "job_id": job_a, "upload_id": upload_b},
            {"tenant_id": tenant_a, "job_id": job_a, "upload_id": upload_deleted},
            {"tenant_id": tenant_a, "job_id": uuid.uuid4(), "upload_id": None},
        ):
            with pytest.raises(ar.ReframeResourceNotFoundError) as exc_info:
                ar.resolve_tenant_reframe_job(
                    storage_root,
                    bad_kwargs["tenant_id"],
                    bad_kwargs["job_id"],
                    "reframed.mp4",
                    session=session,
                    upload_id=bad_kwargs["upload_id"],
                )
            assert exc_info.value.status_code == 404

        # ../ traversal, NUL, and absolute path -> 404
        for bad_rel in ("../escape.mp4", f"../{tenant_b}/secret.mp4", "bad\x00.mp4", "/etc/passwd"):
            with pytest.raises(ar.ReframeResourceNotFoundError) as exc_info:
                ar.resolve_tenant_reframe_job(
                    storage_root,
                    tenant_a,
                    job_a,
                    bad_rel,
                    session=session,
                )
            assert exc_info.value.status_code == 404

        # Symlink escape outside tenant_root -> 404
        outside_file = tmp_path / "outside.mp4"
        outside_file.write_bytes(b"secret")
        tenant_a_dir = storage_root / str(tenant_a)
        tenant_a_dir.mkdir(parents=True, exist_ok=True)
        (tenant_a_dir / "link.mp4").symlink_to(outside_file)
        with pytest.raises(ar.ReframeResourceNotFoundError) as exc_info:
            ar.resolve_tenant_reframe_job(
                storage_root,
                tenant_a,
                job_a,
                "link.mp4",
                session=session,
            )
        assert exc_info.value.status_code == 404
